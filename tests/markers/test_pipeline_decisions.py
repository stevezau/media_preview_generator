"""The order evidence is gathered in, where it stops early, and what gets decided from it."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from unittest.mock import ANY, MagicMock, call, patch

import pytest

from media_preview_generator.ffprobe import Chapter
from media_preview_generator.markers import (
    decide_model,
    decide_sources,
    intro_passes,
    pipeline_context,
    pipeline_currency,
    pipeline_facts,
    pipeline_lookups,
)
from media_preview_generator.markers.audio import season_files, season_members
from media_preview_generator.markers.decide import DECIDE_RULES, DECIDE_RULES_VERSION
from media_preview_generator.markers.decide_model import DecisionStatus
from media_preview_generator.markers.decide_sources import SEASON_CONFIRMED_REASON
from media_preview_generator.markers.models import Candidate, FileIdentity, Marker, MarkerType, MediaIds, Source
from media_preview_generator.markers.outcomes import (
    FileOutcome,
    ServerStatus,
)
from media_preview_generator.markers.pipeline_context import LocalDetectorSpec
from media_preview_generator.markers.sources.online import LookupResult
from media_preview_generator.servers.base import ServerType
from tests.markers.fakes import (
    ready_publisher,
)
from tests.markers.pipeline_helpers import (
    CHAPTERS_BOTH,
    CREDITS_CH,
    CREDITS_DEFAULTS,
    DUR,
    EPISODE_LIMITS,
    INTRO_CH,
    INTRO_ONLY,
    NO_DATA,
    ONLINE_ALONE_REASON,
    TIDB_CREDITS,
    TIDB_INTRO,
    T,
    _clients,
    _ctx,
    _probe,
    _registry,
    _rows,
    _run,
    _state,
    detector_answer,
    short_path_lock_slice,  # noqa: F401 - fixtures
    store_file,
)
from tests.markers.store_seeds import lock_marker

# "online-alone": one online answer and nothing to check it against ends NO_EVIDENCE like "none", but with a reason.
DECISION_CELLS = ("decided", "online-alone", "none", "disabled")


class TestEvidenceAndDecisions:
    def test_what_the_decision_made_of_each_answer_is_stored_with_it(self, store, media):
        ctx = _ctx(store, _registry(media, ServerType.PLEX))

        _run(ctx, media, {"plex-1": ready_publisher()}, probe=_probe(CHAPTERS_BOTH))

        rows = store.get_decisions(store.get_file(media).id)
        assert [(a["source"], a["kind"], a["edges"]) for a in rows[MarkerType.INTRO].answers] == [
            ("chapters", "used", ["start", "end"])
        ]

    def test_chapters_decide_both_and_the_other_sources_are_still_asked(self, store, media):
        reg = _registry(media, ServerType.PLEX, ServerType.JELLYFIN)
        plex, jf = ready_publisher(), ready_publisher("jellyfin_bridge", ("intro", "credits", "recap", "preview"))
        ctx = _ctx(store, reg)
        out, _ = _run(ctx, media, {"plex-1": plex, "jellyfin-1": jf}, probe=_probe(CHAPTERS_BOTH))
        assert out.outcome_key == FileOutcome.PUBLISHED.value
        assert [len(c.calls) for c in ctx.clients.values()] == [1, 1, 1]
        reg.get("plex-1").get_markers.assert_called_once_with("item-plex-1", unknown_if_hidden=True, part_durations=ANY)
        reg.get("jellyfin-1").get_media_segments.assert_called_once_with("item-jellyfin-1")
        for pub, sid in ((plex, "plex-1"), (jf, "jellyfin-1")):
            args, kwargs = pub.write.call_args
            assert args == (f"item-{sid}", [INTRO_CH, CREDITS_CH])
            assert kwargs == {
                "previous": [],
                "own_previous": None,
                "duration_ms": DUR,
                "canonical_path": media,
                "kept_types": frozenset(),
                "limits": EPISODE_LIMITS,
            }
        assert {r["server_id"]: r["status"] for r in out.publisher_rows} == {
            "plex-1": ServerStatus.WRITTEN.value,
            "jellyfin-1": ServerStatus.WRITTEN.value,
        }
        row = _rows(out)["plex-1"]
        assert row["canonical_path"] == media and row["adapter_name"] == "plex_db" and row["server_name"] == "PLEX-1"
        assert _state(store, media, "plex-1").markers == (INTRO_CH, CREDITS_CH)
        assert _state(store, media, "plex-1").status == "written"
        assert _state(store, media, "plex-1").item_id == "item-plex-1"
        assert "intro" in out.message and "credits" in out.message

    def test_second_run_is_up_to_date_without_writes(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        plex = ready_publisher()
        ctx = _ctx(store, reg)
        _run(ctx, media, {"plex-1": plex}, probe=_probe(CHAPTERS_BOTH))
        plex.write.reset_mock()
        out, _ = _run(ctx, media, {"plex-1": plex})
        plex.write.assert_not_called()
        assert out.outcome_key == FileOutcome.UP_TO_DATE.value
        assert out.publisher_rows[0]["status"] == ServerStatus.UP_TO_DATE.value

    # The types decide independently: every cell against "none" on the other side, plus the corner pairings.
    @pytest.mark.parametrize(
        ("intro", "credits"),
        [(cell, "none") for cell in DECISION_CELLS]
        + [("none", cell) for cell in DECISION_CELLS if cell != "none"]
        + [("decided", "decided"), ("online-alone", "decided"), ("disabled", "disabled")],
    )
    def test_per_type_decision_matrix(self, store, media, intro, credits):
        chapters = [Chapter(0, 126_771, "Chapter 1"), Chapter(157_068, 1_295_324, "Chapter 2")]
        online = []
        if intro == "decided":
            chapters.append(Chapter(126_771, 157_068, "Intro"))
        if credits == "decided":
            chapters.append(Chapter(1_295_324, None, "Credits"))
        if intro == "online-alone":
            online.append(TIDB_INTRO)
        if credits == "online-alone":
            online.append(TIDB_CREDITS)
        chapters.sort(key=lambda c: c.start_ms)
        clients = _clients(theintrodb=LookupResult("ok", tuple(online)) if online else NO_DATA)
        raw = {
            "sources": [{"id": "theintrodb", "enabled": True}],
            "detect": {"intro": intro != "disabled", "credits": credits != "disabled"},
        }
        reg = _registry(media, ServerType.PLEX)
        plex = ready_publisher()
        out, _ = _run(
            _ctx(store, reg, clients=clients, settings_raw=raw), media, {"plex-1": plex}, probe=_probe(chapters)
        )

        expected = [m for m, cell in ((INTRO_CH, intro), (CREDITS_CH, credits)) if cell == "decided"]
        if expected:
            status = ServerStatus.WRITTEN
            outcome = FileOutcome.PUBLISHED
            assert plex.write.call_args.args == ("item-plex-1", expected)
        else:
            plex.write.assert_not_called()
            status = ServerStatus.NONE
            outcome = FileOutcome.NO_MARKERS
            assert out.publisher_rows[0]["message"] == "No markers found"
        assert [r["status"] for r in out.publisher_rows] == [status.value]
        assert out.outcome_key == outcome.value
        # The file's summary says why a type has nothing only when there is a reason beyond "nothing found".
        for mtype, cell in ((T.INTRO, intro), (T.CREDITS, credits)):
            if cell == "online-alone":
                assert f"{mtype.value}: none ({ONLINE_ALONE_REASON.format(mtype.value)})" in out.message
            elif cell == "none":
                assert f"{mtype.value}: none" in out.message and f"{mtype.value}: none (" not in out.message
        # Chapters alone never end the search (a normal-priority run asks every source); only nothing to detect does.
        assert len(clients["theintrodb"].calls) == (0 if intro == credits == "disabled" else 1)
        decisions = store.get_decisions(store.get_file(media).id)
        by_cell = {
            "decided": DecisionStatus.DECIDED,
            "online-alone": DecisionStatus.NO_EVIDENCE,
            "none": DecisionStatus.NO_EVIDENCE,
            "disabled": DecisionStatus.DISABLED,
        }
        assert decisions[T.INTRO].status is by_cell[intro] and decisions[T.CREDITS].status is by_cell[credits]
        for mtype, cell, tidb in ((T.INTRO, intro, TIDB_INTRO), (T.CREDITS, credits, TIDB_CREDITS)):
            if cell == "online-alone":
                assert decisions[mtype].reason == ONLINE_ALONE_REASON.format(mtype.value)
                assert (decisions[mtype].proposed_start_ms, decisions[mtype].proposed_end_ms) == (
                    tidb.start_ms,
                    tidb.end_ms,
                )
            elif cell == "none":
                assert decisions[mtype].reason == decide_sources.NO_EVIDENCE_REASON

    def test_recap_is_detected_for_episodes_when_turned_on(self, store, media):
        chapters = (Chapter(0, 40_000, "Previously"), *CHAPTERS_BOTH[1:])
        reg = _registry(media, ServerType.JELLYFIN)
        jf = ready_publisher("jellyfin_bridge", ("intro", "credits", "recap"))
        _run(
            _ctx(store, reg, settings_raw={"detect": {"recap": True}}),
            media,
            {"jellyfin-1": jf},
            probe=_probe(chapters),
        )
        assert jf.write.call_args.args[1] == [Marker(T.RECAP, 0, 40_000, ("chapters",)), INTRO_CH, CREDITS_CH]

    def test_a_lone_online_answer_left_after_a_file_change_removes_the_marker_published_before(self, store, media):
        # The file changed, so the chapter that decided the intro is gone; TheIntroDB alone decides nothing, and a
        # changed file isn't a rule change, so nothing keeps the published intro.
        reg = _registry(media, ServerType.PLEX)
        plex = ready_publisher()
        ctx = _ctx(store, reg, clients=_clients(theintrodb=LookupResult("ok", (TIDB_INTRO,))), settings_raw=INTRO_ONLY)
        _run(ctx, media, {"plex-1": plex}, probe=_probe(CHAPTERS_BOTH[:3]))
        os.utime(media, ns=(3, 3))
        out, _ = _run(ctx, media, {"plex-1": plex}, probe=_probe())
        assert plex.write.call_args.args == ("item-plex-1", [])
        assert plex.write.call_args.kwargs["previous"] == [INTRO_CH]
        assert out.publisher_rows[0]["status"] == ServerStatus.WRITTEN.value
        assert _state(store, media, "plex-1").markers == ()
        decision = store.get_decisions(store.get_file(media).id)[T.INTRO]
        assert (decision.status, decision.reason) == (DecisionStatus.NO_EVIDENCE, ONLINE_ALONE_REASON.format("intro"))
        assert (decision.proposed_start_ms, decision.proposed_end_ms) == (TIDB_INTRO.start_ms, TIDB_INTRO.end_ms)
        # The next run has nothing to send either; Plex already shows that, so the row is up to date.
        out, _ = _run(ctx, media, {"plex-1": plex})
        assert plex.write.call_count == 2
        assert out.publisher_rows[0]["status"] == ServerStatus.UP_TO_DATE.value
        assert out.publisher_rows[0]["message"] == "Up to date"
        assert out.outcome_key == FileOutcome.UP_TO_DATE.value
        assert out.message == f"intro: none ({ONLINE_ALONE_REASON.format('intro')})"

    def test_the_files_message_says_why_each_undecided_type_has_nothing(self, store, media):
        # IntroDB alone can't decide the intro, and two online sources disagree on the credits (neither read the file,
        # so neither decides): the file's message gives each type's reason; the row says only that nothing was found.
        reg = _registry(media, ServerType.PLEX)
        plex = ready_publisher()
        clients = _clients(
            introdb=LookupResult("ok", (Candidate(T.INTRO, 127_894, 156_824, Source.INTRODB),)),
            skipdb=LookupResult("ok", (Candidate(T.CREDITS, 1_200_000, None, Source.SKIPDB),)),
            theintrodb=LookupResult("ok", (Candidate(T.CREDITS, 1_290_000, None, Source.THEINTRODB),)),
        )
        out, _ = _run(_ctx(store, reg, clients=clients), media, {"plex-1": plex})
        assert out.outcome_key == FileOutcome.NO_MARKERS.value
        assert _rows(out)["plex-1"]["status"] == ServerStatus.NONE.value
        assert _rows(out)["plex-1"]["message"] == "No markers found"
        assert out.message == (
            "intro: none (only IntroDB has the intro; an online answer needs a check against the file); "
            "credits: none (sources disagree: IntroDB/TheIntroDB, SkipDB)"
        )
        decisions = store.get_decisions(store.get_file(media).id)
        assert decisions[T.INTRO].status is decisions[T.CREDITS].status is DecisionStatus.NO_EVIDENCE
        assert (decisions[T.INTRO].proposed_start_ms, decisions[T.INTRO].proposed_end_ms) == (127_894, 156_824)
        assert decisions[T.CREDITS].proposed_start_ms == 1_290_000  # TheIntroDB outranks SkipDB
        plex.write.assert_not_called()

    @pytest.mark.parametrize(
        ("source", "priority"), [(Source.INTRODB, 2), (Source.THEINTRODB, 3)], ids=["introdb", "theintrodb-at-low"]
    )
    @pytest.mark.parametrize(
        ("start", "end", "agrees"),
        [
            (125_000, 157_500, True),  # season audio reads the file: its end and its later start
            (60_000, 100_000, False),
        ],
        ids=["agrees", "disagrees"],
    )
    def test_an_intro_season_audio_decided_alone_meets_online_answers_on_their_schedule(
        self, store, media, source, priority, start, end, agrees
    ):
        # Season audio decides an intro alone when nothing else answers, but the online sources are
        # still asked on their schedule (a "no entry" again after NO_DATA_RETRY): one that later agrees confirms it; one
        # that disagrees shares nothing with it, so the intro is left undecided, a new
        # answer, so the published marker isn't kept. TheIntroDB isn't kept for chapters-only files here, even at Low.
        reg = _registry(media, ServerType.PLEX)
        plex = ready_publisher()
        clients = _clients()
        audio = Candidate(T.INTRO, 126_000, 157_000, Source.SEASON_AUDIO, 1.0, "3/3")
        spec = LocalDetectorSpec(
            Source.SEASON_AUDIO, frozenset({T.INTRO}), MagicMock(return_value=detector_answer(audio))
        )
        first = datetime.now(UTC)  # the store stamps answers with the real clock

        def run(when):
            ctx = _ctx(store, reg, clients=clients, detectors=(spec,), settings_raw=INTRO_ONLY, now=lambda: when)
            ctx.priority = lambda: priority
            return _run(ctx, media, {"plex-1": plex}, stage="process")[0]

        assert run(first).outcome_key == FileOutcome.PUBLISHED.value
        assert plex.write.call_args.args[1] == [Marker(T.INTRO, 126_000, 157_000, ("season_audio",))]
        run(first + pipeline_lookups.NO_DATA_RETRY - timedelta(days=1))
        assert [len(c.calls) for c in clients.values()] == [1, 1, 1]  # not due yet: nothing asked again

        clients[source.value].result = LookupResult("ok", (Candidate(T.INTRO, start, end, source),))
        run(first + pipeline_lookups.no_data_retry(store.get_file(media).id) + timedelta(days=1))

        assert len(clients[source.value].calls) == 2
        decision = store.get_decisions(store.get_file(media).id)[T.INTRO]
        if agrees:
            marker = Marker(T.INTRO, 126_000, 157_000, (source.value, "season_audio"))
            assert (decision.status, decision.reason) == (
                DecisionStatus.DECIDED,
                f"sources agree: {source.value}, season_audio",
            )
            assert store.get_markers(store.get_file(media).id)[T.INTRO][0] == marker
        else:
            assert (decision.status, decision.reason) == (
                DecisionStatus.NO_EVIDENCE,
                "sources disagree: IntroDB/TheIntroDB, season audio",
            )
            assert T.INTRO not in store.get_markers(store.get_file(media).id)

    def test_online_order_early_stop_and_dependent_sources(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        intro_tidb = LookupResult("ok", (TIDB_INTRO,))
        intro_idb = LookupResult("ok", (Candidate(T.INTRO, 128_000, 160_000, Source.INTRODB),))
        intro_skip = LookupResult(
            "ok",
            (
                Candidate(T.INTRO, 129_000, 157_800, Source.SKIPDB),
                Candidate(T.CREDITS, 1_296_000, 1_320_000, Source.SKIPDB),
            ),
        )
        clients = _clients(theintrodb=intro_tidb, introdb=intro_idb, skipdb=intro_skip)
        ctx = _ctx(store, reg, clients=clients, settings_raw=INTRO_ONLY)
        plex = ready_publisher()
        out, _ = _run(ctx, media, {"plex-1": plex})
        # IntroDB and TheIntroDB are one source, so SkipDB is still asked; it agrees and the search stops there.
        assert [len(c.calls) for c in clients.values()] == [1, 1, 1]
        call = clients["theintrodb"].calls[0]
        assert call["ids"] == MediaIds("episode", None, None, "275274", 1, 1)
        assert call["duration_ms"] == DUR and call["priority"] == 2
        # The agreed end is TheIntroDB's (first in source order); the start is the latest of the agreeing sources.
        assert plex.write.call_args.args[1] == [Marker(T.INTRO, 129_000, 156_824, ("theintrodb", "introdb", "skipdb"))]
        assert out.outcome_key == FileOutcome.PUBLISHED.value

    def test_stops_querying_once_everything_is_decided(self, store, media):
        # SkipDB alone never decides (rule 6), so TheIntroDB, next in the order, is asked; once the two agree the intro
        # is decided and IntroDB, after them, isn't.
        reg = _registry(media, ServerType.PLEX)
        clients = _clients(
            skipdb=LookupResult("ok", (Candidate(T.INTRO, 127_000, 157_000, Source.SKIPDB),)),
            theintrodb=LookupResult("ok", (Candidate(T.INTRO, 127_500, 157_200, Source.THEINTRODB),)),
        )
        raw = {
            "sources": [{"id": "skipdb", "enabled": True}, {"id": "theintrodb", "enabled": True}],
            "detect": {"intro": True, "credits": False},
        }
        plex = ready_publisher()
        _run(_ctx(store, reg, clients=clients, settings_raw=raw), media, {"plex-1": plex})
        assert plex.write.call_args.args[1] == [Marker(T.INTRO, 127_500, 157_000, ("skipdb", "theintrodb"))]
        assert [len(c.calls) for c in clients.values()] == [1, 0, 1]
        # The server is still read before the first publish: its own marker could shorten the decided skip (rule 7).
        reg.get("plex-1").get_markers.assert_called_once_with("item-plex-1", unknown_if_hidden=True, part_durations=ANY)

    def test_a_server_read_after_everything_is_decided_shortens_agreed_credits(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        plex_server = reg.get("plex-1")
        plex_server.get_markers.return_value = [
            {"type": "credits", "start_ms": 1_255_500, "end_ms": DUR, "final": True}
        ]
        plex_server.get_part_durations.return_value = [DUR]
        clients = _clients(
            introdb=LookupResult("ok", (Candidate(T.CREDITS, 1_239_000, None, Source.INTRODB),)),
            skipdb=LookupResult("ok", (Candidate(T.CREDITS, 1_241_000, None, Source.SKIPDB),)),
        )
        plex = ready_publisher()
        _run(_ctx(store, reg, clients=clients, settings_raw=CREDITS_DEFAULTS), media, {"plex-1": plex})
        shortened = Marker(T.CREDITS, 1_255_500, DUR, ("introdb", "skipdb", "server_markers"))
        assert plex.write.call_args.args == ("item-plex-1", [shortened])
        decision = store.get_decisions(store.get_file(media).id)[T.CREDITS]
        assert decision.reason == "sources agree: introdb, skipdb; start shortened to the server's own marker (plex-1)"
        plex_server.get_markers.assert_called_once_with("item-plex-1", unknown_if_hidden=True, part_durations=ANY)

    def test_chapters_alone_keep_the_search_open_so_agreeing_sources_veto_them_on_the_first_run(self, store, media):
        # The generic "Intro" chapter is the cold open (0-95 s); the theme sits in an unnamed chapter
        # (95-126 s) that IntroDB and SkipDB agree on. A normal run must not stop at the chapter.
        chapters = (
            Chapter(0, 95_000, "Intro"),
            Chapter(95_000, 126_000, "Chapter 2"),
            Chapter(126_000, 1_300_000, "Chapter 3"),
            Chapter(1_300_000, None, "Chapter 4"),
        )
        reg = _registry(media, ServerType.JELLYFIN)
        jf = ready_publisher("jellyfin_bridge")
        clients = _clients(
            introdb=LookupResult("ok", (Candidate(T.INTRO, 95_500, 126_000, Source.INTRODB),)),
            skipdb=LookupResult("ok", (Candidate(T.INTRO, 96_000, 125_400, Source.SKIPDB),)),
        )
        raw = {
            "sources": [
                {"id": "chapters", "enabled": True},
                {"id": "introdb", "enabled": True},
                {"id": "skipdb", "enabled": True},
                {"id": "theintrodb", "enabled": False},
            ],
            "detect": {"intro": True, "credits": False},
        }
        for force in (False, False, True, False):
            ctx = _ctx(store, reg, clients=clients, settings_raw=raw, force=force)
            out, _ = _run(ctx, media, {"jellyfin-1": jf}, probe=_probe(chapters, duration=1_420_000))
            decision = store.get_decisions(store.get_file(media).id)[T.INTRO]
            assert (decision.status, decision.reason) == (
                DecisionStatus.NO_EVIDENCE,
                "chapters contradicted by agreeing sources: IntroDB, SkipDB",
            )
            assert (decision.proposed_start_ms, decision.proposed_end_ms) == (0, 95_000)
            assert out.outcome_key == FileOutcome.NO_MARKERS.value
        jf.write.assert_not_called()  # never published, so nothing to take back
        # The first run asked both; the forced run asked again; normal runs reuse the stored answers.
        assert (len(clients["introdb"].calls), len(clients["skipdb"].calls)) == (2, 2)

    @pytest.mark.parametrize(
        ("priority", "chapters", "force", "theintrodb_asked"),
        [
            (3, CHAPTERS_BOTH, False, False),  # Low: TheIntroDB's daily budget isn't spent only to confirm chapters
            (2, CHAPTERS_BOTH, False, True),  # Normal (webhook follow-ups) may spend it
            (1, CHAPTERS_BOTH, False, True),  # High (Inspector re-detect) may spend it
            (3, CHAPTERS_BOTH[:3], False, True),  # credits still open: TheIntroDB might decide them
            (3, CHAPTERS_BOTH, True, True),  # a forced re-detect asks every source
        ],
        ids=["low", "normal", "high", "low-credits-open", "low-forced"],
    )
    def test_theintrodb_is_skipped_at_low_priority_when_only_confirming_chapters(
        self, store, media, priority, chapters, force, theintrodb_asked
    ):
        reg = _registry(media, ServerType.PLEX)
        clients = _clients()
        ctx = _ctx(store, reg, clients=clients, force=force)
        ctx.priority = lambda: priority
        _run(ctx, media, {"plex-1": ready_publisher()}, probe=_probe(chapters))
        assert len(clients["theintrodb"].calls) == (1 if theintrodb_asked else 0)
        assert [c["priority"] for c in clients["theintrodb"].calls] == ([priority] if theintrodb_asked else [])
        # The free sources and the servers are still asked: two of them agreeing could still veto the chapters.
        assert (len(clients["introdb"].calls), len(clients["skipdb"].calls)) == (1, 1)
        reg.get("plex-1").get_markers.assert_called_once_with("item-plex-1", unknown_if_hidden=True, part_durations=ANY)

    def test_a_lone_online_answer_writes_nothing_and_the_file_says_why(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        clients = _clients(theintrodb=LookupResult("ok", (TIDB_INTRO,)))
        plex = ready_publisher()
        out, _ = _run(_ctx(store, reg, clients=clients, settings_raw=INTRO_ONLY), media, {"plex-1": plex})
        assert out.outcome_key == FileOutcome.NO_MARKERS.value
        plex.write.assert_not_called()
        assert out.publisher_rows[0]["status"] == ServerStatus.NONE.value
        assert out.message == f"intro: none ({ONLINE_ALONE_REASON.format('intro')})"
        decision = store.get_decisions(store.get_file(media).id)[T.INTRO]
        assert (decision.status, decision.reason) == (DecisionStatus.NO_EVIDENCE, ONLINE_ALONE_REASON.format("intro"))
        assert (decision.proposed_start_ms, decision.proposed_end_ms) == (TIDB_INTRO.start_ms, TIDB_INTRO.end_ms)

    def test_disabled_source_is_not_queried_and_its_stored_evidence_is_ignored(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        rec = store_file(store, media, season_key=os.path.dirname(media))
        store.replace_evidence(rec.id, Source.SKIPDB, [Candidate(T.INTRO, 127_000, 157_000, Source.SKIPDB)])
        clients = _clients(theintrodb=LookupResult("ok", (TIDB_INTRO,)))
        raw = {
            "sources": [{"id": "theintrodb", "enabled": True}, {"id": "skipdb", "enabled": False}],
            "detect": {"intro": True, "credits": False},
        }
        plex = ready_publisher()
        out, _ = _run(_ctx(store, reg, clients=clients, settings_raw=raw), media, {"plex-1": plex})
        assert clients["skipdb"].calls == []
        assert out.outcome_key == FileOutcome.NO_MARKERS.value  # skipdb's stored agreement doesn't count
        decision = store.get_decisions(rec.id)[T.INTRO]
        assert (decision.status, decision.reason) == (DecisionStatus.NO_EVIDENCE, ONLINE_ALONE_REASON.format("intro"))

    def test_a_lock_wins_over_an_online_answer_without_asking_any_source(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        plex = ready_publisher()
        rec = store_file(store, media)
        locked = Marker(T.INTRO, 5_000, 30_000, ("user",), locked=True)
        lock_marker(store, rec.id, (locked,))
        clients = _clients(theintrodb=LookupResult("ok", (TIDB_INTRO,)))
        out, _ = _run(
            _ctx(store, reg, clients=clients, settings_raw=INTRO_ONLY),
            media,
            {"plex-1": plex},
        )
        assert all(c.calls == [] for c in clients.values())
        assert store.get_decisions(rec.id)[T.INTRO].status is DecisionStatus.DECIDED
        assert plex.write.call_args.args[1] == [locked]
        assert out.message == "intro 0:05–0:30 (your edits)"

    def test_locked_marker_beats_chapters_and_survives_a_file_change(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        plex = ready_publisher()
        ctx = _ctx(store, reg)
        _run(ctx, media, {"plex-1": plex}, probe=_probe(CHAPTERS_BOTH))
        locked = Marker(T.INTRO, 5_000, 30_000, ("user",), locked=True)
        lock_marker(store, store.get_file(media).id, (locked,))
        out, _ = _run(ctx, media, {"plex-1": plex})
        assert plex.write.call_args.args[1] == [locked, CREDITS_CH]
        os.utime(media, ns=(4, 4))
        _run(ctx, media, {"plex-1": plex}, probe=_probe(CHAPTERS_BOTH))
        assert plex.write.call_count == 3
        assert plex.write.call_args.args[1] == [locked, CREDITS_CH]


class TestSeasonOpenings:
    """A short opening IntroDB doesn't list yet counts when it lists the same one for two other episodes of the season
    (``season_openings.season_opening_ends``)."""

    SOURCES = {
        "sources": [{"id": "introdb", "enabled": True}, {"id": "season_audio", "enabled": True}],
        "detect": {"intro": True, "credits": False},
    }

    @staticmethod
    def _store(store, path, **ends):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb"):
            pass
        identity = FileIdentity(path, 1, 1)
        rec = store.upsert_file(identity, duration_ms=1_320_000, season_key=os.path.dirname(path), is_movie=False)
        for source, end_ms in ends.items():
            store.replace_evidence(rec.id, Source(source), [Candidate(T.INTRO, 0, end_ms, Source(source))])

    def _decided(self, store, media, sources=None, found=16_000):
        self._store(store, media, season_audio=found)
        audio = pipeline_context.LocalDetectorSpec(
            Source.SEASON_AUDIO, frozenset({T.INTRO}), lambda rec, **kwargs: detector_answer()
        )
        reg = _registry(media, ServerType.PLEX)
        ctx = _ctx(store, reg, settings_raw=sources or self.SOURCES, detectors=(audio,))
        return intro_passes.decide_from_stored(ctx, store.get_file(media), frozenset({T.INTRO}))[T.INTRO]

    CONFIRMED = {"season_audio": 16_300, "introdb": 16_000}

    @pytest.mark.parametrize(
        ("others", "ends", "decided"),
        [
            (["Show S01E02", "Show S01E03"], CONFIRMED, True),
            (["Show S01E02"], CONFIRMED, False),
            (["Show S01E02 1080p", "Show S01E02 2160p"], CONFIRMED, False),
            (["Show S01E01 2160p", "Show S01E02"], CONFIRMED, False),
            (["Show S01E02", "Show S01E03"], {"season_audio": 16_300}, False),
            (["Show S01E02", "Show S01E03"], {"season_audio": 19_000, "introdb": 19_000}, False),
            (["Show S01E02", "Show S01E03"], {"introdb": 16_500}, True),  # Peppa Pig: no sound compared there
            (["Show S01E02", "Show S01E03"], {"season_audio": 16_300, "introdb": 18_900}, True),
            (["Show S01E02", "Show S01E03"], {"season_audio": 16_300, "introdb": 30_000}, False),
            (["Show S01E02", "Show S01E03"], {"skipdb": 16_000}, False),
        ],
        ids=[
            "two",
            "one",
            "one-in-two-versions",
            "its-own-other-version",
            "nobody-confirmed-them",
            "another-opening",
            "listed-only",
            "listed-a-little-later",
            "listed-elsewhere",
            "skipdb-only",
        ],
    )
    def test_two_other_episodes_vouch_for_a_new_one(self, store, media, others, ends, decided):
        for name in others:
            self._store(store, os.path.join(os.path.dirname(media), f"{name}.mkv"), **ends)
        d = self._decided(store, media)
        assert d.markers == ((Marker(T.INTRO, 0, 16_000, ("season_audio",)),) if decided else ())

    @pytest.mark.parametrize(
        ("others", "end_ms", "named", "decided"),
        [
            (("Show S01E02", "Show S01E03"), 16_300, True, True),
            (("Show S01E02",), 16_300, True, False),
            (("Show S01E02", "Show S01E03"), 16_300, False, False),
            (("Show S01E02", "Show S01E03"), 17_100, True, False),
        ],
        ids=["two", "one", "no-name-in-them", "another-opening"],
    )
    def test_two_that_show_the_shows_name_vouch_for_one_whose_logo_was_misread(
        self, store, media, others, end_ms, named, decided
    ):
        """Futurama S06: "FUTURAMA" reads as "EUTURAMA" in most episodes."""
        for name in others:
            path = os.path.join(os.path.dirname(media), f"{name}.mkv")
            self._store(store, path)
            opening = Candidate(T.INTRO, 0, end_ms, Source.SEASON_AUDIO, shows_name=named)
            store.replace_evidence(store.get_file(path).id, Source.SEASON_AUDIO, [opening])
        d = self._decided(store, media)
        assert d.markers == ((Marker(T.INTRO, 0, 16_000, ("season_audio",)),) if decided else ())
        assert d.reason.startswith(SEASON_CONFIRMED_REASON) is decided

    def test_another_season_in_the_same_folder_confirms_nothing(self, store, media):
        for name in ("Show S02E02", "Show S02E03"):
            self._store(store, os.path.join(os.path.dirname(media), f"{name}.mkv"), **self.CONFIRMED)
        assert self._decided(store, media).markers == ()

    def test_the_seasons_folder_on_another_disk_counts(self, store, media, monkeypatch, tmp_path):
        elsewhere = tmp_path / "disk2" / "Show" / "Season 01"
        episodes = [media]
        for name in ("Show S01E02", "Show S01E03"):
            episodes.append(str(elsewhere / f"{name}.mkv"))
            self._store(store, episodes[-1], **self.CONFIRMED)
        group = season_files.SeasonGroup(os.path.dirname(media), tuple(sorted(episodes)))
        monkeypatch.setattr(season_members.SeasonView, "group", lambda self, path=None: group)
        assert self._decided(store, media).markers == (Marker(T.INTRO, 0, 16_000, ("season_audio",)),)

    @pytest.mark.parametrize(
        ("later", "stays"),
        [
            ("others-gone", True),
            ("others-gone-skipdb-gave-the-end", True),
            ("introdb-disagrees", False),
            ("season-audio-finds-another-end", False),
            ("others-there-and-corrected", False),
        ],
    )
    def test_an_opening_the_season_confirmed_stays_once_the_others_are_gone(self, store, media, later, stays):
        """The episodes that confirmed it can be deleted, or be on a disk that can't be read now."""
        others = [os.path.join(os.path.dirname(media), f"Show S01E0{n}.mkv") for n in (2, 3)]
        for path in others:
            self._store(store, path, **self.CONFIRMED)
        sources, end = self.SOURCES, 16_000
        if later == "others-gone-skipdb-gave-the-end":
            end = 18_500
            self._store(store, media, skipdb=end)
            order = [{"id": name, "enabled": True} for name in ("introdb", "skipdb", "season_audio")]
            sources = {**self.SOURCES, "sources": order}
        first = self._decided(store, media, sources)
        assert [(m.start_ms, m.end_ms) for m in first.markers] == [(0, end)]
        rec = store.get_file(media)
        store.save_decisions(rec.id, {T.INTRO: first}, settings_fingerprint="f")

        for path in others:
            if later == "others-there-and-corrected":
                store.replace_evidence(store.get_file(path).id, Source.INTRODB, [])
            else:
                os.remove(path)
        if later == "introdb-disagrees":
            store.replace_evidence(rec.id, Source.INTRODB, [Candidate(T.INTRO, 0, 10_500, Source.INTRODB)])
        found = 10_900 if later == "season-audio-finds-another-end" else 16_000
        assert self._decided(store, media, sources, found).markers == (first.markers if stays else ())

    def test_a_logo_an_older_version_published_never_counts_as_confirmed(self, store, media):
        self._store(store, media, season_audio=16_000)
        old = decide_model.TypeDecision(
            T.INTRO,
            DecisionStatus.DECIDED,
            (Marker(T.INTRO, 0, 16_000, ("season_audio",)),),
            None,
            "single source (season_audio)",
        )
        store.save_decisions(store.get_file(media).id, {T.INTRO: old}, settings_fingerprint="f")
        assert self._decided(store, media).markers == ()

    def test_a_short_opening_leaves_the_chapter_to_decide(self, store, media):
        """A chapter waits for season audio while IntroDB ends inside it. A logo at the start is no answer to that."""
        rec = store.upsert_file(
            FileIdentity(media, 1, 1), duration_ms=1_320_000, season_key=os.path.dirname(media), is_movie=False
        )
        store.replace_evidence(rec.id, Source.CHAPTERS, [Candidate(T.INTRO, 60_000, 150_000, Source.CHAPTERS)])
        store.replace_evidence(rec.id, Source.INTRODB, [Candidate(T.INTRO, 60_000, 120_000, Source.INTRODB)])
        sources = {
            **self.SOURCES,
            "sources": [{"id": name, "enabled": True} for name in ("chapters", "introdb", "season_audio")],
        }
        assert self._decided(store, media, sources).markers == (Marker(T.INTRO, 60_000, 150_000, ("chapters",)),)

    def test_a_source_turned_off_confirms_nothing(self, store, media):
        for name in ("Show S01E02", "Show S01E03"):
            self._store(store, os.path.join(os.path.dirname(media), f"{name}.mkv"), **self.CONFIRMED)
        off = {
            **self.SOURCES,
            "sources": [{"id": "introdb", "enabled": False}, {"id": "season_audio", "enabled": True}],
        }
        assert self._decided(store, media, off).markers == ()


class TestShortOpeningPublishedBeforeTheyNeededConfirming:
    """What an older version published for a short opening, after an ordinary job and after Redo reads season audio
    again. Season audio answers the same stretch each time."""

    AUDIO = Candidate(T.INTRO, 0, 16_000, Source.SEASON_AUDIO)

    def _job(self, store, media, plex, clients, version, *, redo_older=False):
        audio = pipeline_context.LocalDetectorSpec(
            Source.SEASON_AUDIO,
            frozenset({T.INTRO}),
            lambda rec, **kwargs: detector_answer(self.AUDIO),
            stores=frozenset({Source.SEASON_AUDIO, Source.SEASON_AUDIO_PREVIOUS}),
            needs_worker=lambda file, ctx: False,
            compared=lambda file, ctx: True,
            version=version,
        )
        ctx = _ctx(
            store,
            _registry(media, ServerType.PLEX),
            clients=clients,
            settings_raw=TestSeasonOpenings.SOURCES,
            detectors=(audio,),
            redo_older=redo_older,
        )
        _run(ctx, media, {"plex-1": plex})
        return store.get_markers(store.get_file(media).id).get(T.INTRO, ())

    def test_a_short_opening_found_again_takes_no_other_marker_off(self, store, media):
        """An intro a lone chapter decided under older rules, which today's leave out: season audio reading a logo at
        the
        start for the first time is no news against it."""
        chapter = Marker(T.INTRO, 60_000, 90_000, ("chapters",))
        kept = decide_model.TypeDecision(T.INTRO, DecisionStatus.DECIDED, (chapter,), None, "chapters")
        rec = store.upsert_file(
            FileIdentity(media, 1, 1), duration_ms=1_320_000, season_key=os.path.dirname(media), is_movie=False
        )
        store.save_decisions(rec.id, {T.INTRO: kept}, settings_fingerprint="f")
        store.replace_evidence(rec.id, Source.CHAPTERS, [Candidate(T.INTRO, 60_000, 90_000, Source.CHAPTERS)])
        store.replace_evidence(rec.id, Source.SEASON_AUDIO, [self.AUDIO], version=2)
        audio = pipeline_context.LocalDetectorSpec(
            Source.SEASON_AUDIO, frozenset({T.INTRO}), lambda rec, **kwargs: detector_answer(self.AUDIO), version=2
        )
        ctx = _ctx(store, _registry(media, ServerType.PLEX), detectors=(audio,))
        store.record_version_reruns([(media, DECIDE_RULES, DECIDE_RULES_VERSION - 1)])
        store.set_publish_state(rec.id, "plex-1", item_id="item-plex-1", markers=[chapter], status="written")
        today = decide_model.TypeDecision(T.INTRO, DecisionStatus.NO_EVIDENCE, (), None, "today's rules")
        out = pipeline_currency.keep_published_before_rule_change(ctx, store.get_file(media), {T.INTRO: today})
        assert out[T.INTRO].markers == (chapter,)

    @pytest.mark.parametrize("ordinary_job_between", [False, True])
    @pytest.mark.parametrize("confirmed", [False, True], ids=["logo-only-season-audio-found", "introdb-agrees"])
    def test_redo_takes_off_only_what_nobody_confirms(self, store, media, monkeypatch, confirmed, ordinary_job_between):
        plex = ready_publisher()
        found = (Candidate(T.INTRO, 0, 16_000, Source.INTRODB),) if confirmed else ()
        clients = _clients(introdb=LookupResult("ok" if confirmed else "no_data", found))
        with monkeypatch.context() as older:
            older.setattr(decide_model, "MIN_ONLINE_INTRO_AT_START_MS", 10_000)
            assert self._job(store, media, plex, clients, 1)
        store.record_version_reruns([(media, DECIDE_RULES, DECIDE_RULES_VERSION - 1)])

        if ordinary_job_between:
            assert self._job(store, media, plex, clients, 2), "an upgrade alone takes nothing off"
        markers = self._job(store, media, plex, clients, 2, redo_older=True)

        assert [(m.start_ms, m.end_ms) for m in markers] == ([(0, 16_000)] if confirmed else [])


class TestFrameRateIgnoresStaleServerMarkers:
    """Online times are read on the file's clock only when another group's answer could agree with them; a server
    marker made for an earlier file (``Candidate.stale``) is dropped by decide first, so it never warrants a read."""

    ORDER = ("introdb", "server_markers")

    @pytest.mark.parametrize(("stale", "read"), [(False, True), (True, False)], ids=["this-file", "earlier-file"])
    def test_a_plex_marker_warrants_reading_the_rate_only_when_made_for_this_file(self, stale, read):
        # A 25 fps episode: IntroDB's film-rate times and Plex's marker made for the old Blu-ray file.
        ctx = MagicMock()
        ctx.store.get_frame_rate.return_value = (False, None)
        rec = MagicMock(duration_ms=2_498_304)
        evidence = [
            Candidate(T.INTRO, 324_000, 354_000, Source.INTRODB),
            Candidate(T.INTRO, 310_000, 338_000, Source.SERVER_MARKERS, origin="plex-1", stale=stale),
        ]
        with patch.object(pipeline_facts, "frame_rate_of", return_value=25.0) as read_rate:
            rate = pipeline_facts.frame_rate_for_decision(ctx, rec, evidence, self.ORDER)
        assert read_rate.call_args_list == ([call(ctx, rec)] if read else [])
        assert rate == (25.0 if read else None)
