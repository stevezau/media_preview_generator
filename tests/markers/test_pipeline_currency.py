"""When a stored answer is read or decided again: rules versions, prior markers and force."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.ffprobe import Chapter
from media_preview_generator.markers import (
    decide_model,
    decide_sources,
    intro_passes,
    pipeline,
    pipeline_context,
    pipeline_facts,
    pipeline_log,
    pipeline_lookups,
)
from media_preview_generator.markers.decide import DECIDE_RULES, DECIDE_RULES_VERSION
from media_preview_generator.markers.decide import decide as decide_mod
from media_preview_generator.markers.decide_model import DecisionStatus
from media_preview_generator.markers.decision_rules import RowState
from media_preview_generator.markers.job_log import RunNotes
from media_preview_generator.markers.models import Candidate, Marker, MarkerType, Source
from media_preview_generator.markers.outcomes import (
    FileOutcome,
    ServerStatus,
)
from media_preview_generator.markers.pipeline_context import LocalDetectorSpec
from media_preview_generator.markers.publishers.base import (
    Capability,
    CapabilityReport,
)
from media_preview_generator.markers.settings import load_global, validate_global
from media_preview_generator.markers.sources.online import LookupResult
from media_preview_generator.markers.sources.server_markers import READER_VERSION
from media_preview_generator.markers.store_rows import EvidenceRow
from media_preview_generator.servers.base import ServerType
from tests.markers.fakes import (
    ready_publisher,
    ready_publisher_for,
)
from tests.markers.pipeline_helpers import (
    CHAPTERS_BOTH,
    CREDITS_CH,
    DUR,
    EPISODE_IDS,
    EPISODE_LIMITS,
    INTRO_CH,
    INTRO_DEFAULTS,
    INTRO_ONLY,
    NO_DATA,
    ONLINE_ALONE_REASON,
    TIDB_INTRO,
    T,
    _clients,
    _ctx,
    _probe,
    _registry,
    _run,
    _state,
    _ticks,
    detector_answer,
    short_path_lock_slice,  # noqa: F401 - fixtures
    store_file,
)


class TestRulesVersions:
    """Evidence made by older chapter rules, parsers or server readers is derived again on the next normal run."""

    MUSHOKU_S01E06 = (
        Chapter(0, 274_700, "Intro"),
        Chapter(274_700, 363_900, "OP"),
        Chapter(363_900, 1_300_000, "Part A"),
        Chapter(1_300_000, None, "ED"),
    )

    @pytest.mark.parametrize("stored_version", [None, pipeline.CHAPTER_RULES_VERSION - 1], ids=["unversioned", "older"])
    def test_chapters_from_older_rules_are_read_again(self, store, media, stored_version):
        # Scanned before the cold-open rule, the generic "Intro" chapter (the cold open) was kept.
        reg = _registry(media, ServerType.JELLYFIN)
        jf = ready_publisher("jellyfin_bridge")
        raw = {"sources": [{"id": "chapters", "enabled": True}], "detect": {"intro": True, "credits": False}}
        probe = _probe(self.MUSHOKU_S01E06, duration=1_420_000)
        _run(_ctx(store, reg, settings_raw=raw), media, {"jellyfin-1": jf}, probe=probe)
        rec = store.get_file(media)
        old_rule = Candidate(T.INTRO, 0, 274_700, Source.CHAPTERS, origin="Intro")
        store.replace_evidence(rec.id, Source.CHAPTERS, [old_rule], version=stored_version)
        out, probe_mock = _run(_ctx(store, reg, settings_raw=raw), media, {"jellyfin-1": jf}, probe=probe)
        assert probe_mock.call_count == 1
        assert store.evidence_version(rec.id, Source.CHAPTERS) == pipeline.CHAPTER_RULES_VERSION
        assert store.get_markers(rec.id)[T.INTRO][0] == Marker(T.INTRO, 274_700, 363_900, ("chapters",))
        # With the current version stored nothing is probed again.
        _, probe_mock = _run(_ctx(store, reg, settings_raw=raw), media, {"jellyfin-1": jf}, probe=probe)
        assert probe_mock.call_count == 0

    # An anime episode whose ED chapter is named "Ending", which the rules read as credits from
    # CHAPTER_RULES_VERSION 2.
    ENDING_S02E01 = (
        Chapter(0, 187_000, "Opening"),
        Chapter(187_000, 1_323_000, "Part B"),
        Chapter(1_323_000, 1_413_000, "Ending"),
        Chapter(1_413_000, 1_422_000, "Preview"),
    )

    @pytest.mark.parametrize("stored_version", [None, pipeline.CHAPTER_RULES_VERSION - 1], ids=["unversioned", "older"])
    def test_an_ending_chapter_stored_by_older_rules_is_read_again(self, store, media, stored_version):
        # The bump is what carries the "Ending" rule to a file the app has already probed: with the old
        # version stored there is no credits marker, and the re-read is the only thing that creates one.
        reg = _registry(media, ServerType.JELLYFIN)
        jf = ready_publisher("jellyfin_bridge")
        raw = {"sources": [{"id": "chapters", "enabled": True}], "detect": {"intro": False, "credits": True}}
        probe = _probe(self.ENDING_S02E01, duration=1_422_000)
        _run(_ctx(store, reg, settings_raw=raw), media, {"jellyfin-1": jf}, probe=probe)
        rec = store.get_file(media)
        store.replace_evidence(rec.id, Source.CHAPTERS, [], version=stored_version)
        _, probe_mock = _run(_ctx(store, reg, settings_raw=raw), media, {"jellyfin-1": jf}, probe=probe)
        assert probe_mock.call_count == 1
        assert store.evidence_version(rec.id, Source.CHAPTERS) == pipeline.CHAPTER_RULES_VERSION
        assert store.get_markers(rec.id)[T.CREDITS][0] == Marker(T.CREDITS, 1_323_000, 1_413_000, ("chapters",))
        # And the other half of why the bump is needed: at the current version the file is never read
        # again, so a rule change that forgot to bump would never reach a file the app had seen.
        store.replace_evidence(rec.id, Source.CHAPTERS, [], version=pipeline.CHAPTER_RULES_VERSION)
        _, probe_mock = _run(_ctx(store, reg, settings_raw=raw), media, {"jellyfin-1": jf}, probe=probe)
        assert probe_mock.call_count == 0

    @pytest.mark.parametrize("server_ids", [None, EPISODE_IDS], ids=["server says nothing", "server says episode"])
    def test_an_ending_chapter_is_not_credits_for_a_file_whose_path_has_no_sxxeyy(self, store, ambiguous, server_ids):
        # The rule reads the kind from the PATH, not the resolved kind, so the stored candidates can never
        # disagree with the input that derived them (the evidence cache only re-reads on the rules version).
        # "Server says episode" is therefore a deliberate miss, and it is the cell that tells the two inputs
        # apart: measured cost is zero on a large anime library, because every file with an "Ending"
        # chapter names a season and episode in the path.
        reg = _registry(ambiguous, ServerType.JELLYFIN)
        reg.get("jellyfin-1").get_external_ids.return_value = server_ids
        jf = ready_publisher("jellyfin_bridge")
        raw = {"sources": [{"id": "chapters", "enabled": True}], "detect": {"intro": False, "credits": True}}
        probe = _probe(self.ENDING_S02E01, duration=1_422_000)
        _run(_ctx(store, reg, settings_raw=raw), ambiguous, {"jellyfin-1": jf}, probe=probe)
        rec = store.get_file(ambiguous)
        assert [(r.type, r.label) for r in store.evidence_rows(rec.id) if r.source is Source.CHAPTERS] == [
            (T.INTRO, "Opening"),
            (T.PREVIEW, "Preview"),
        ]
        assert next(iter(store.get_markers(rec.id).get(T.CREDITS, ())), None) is None

    @pytest.mark.parametrize("source", [Source.THEINTRODB, Source.INTRODB, Source.SKIPDB], ids=lambda s: s.value)
    def test_online_answers_from_an_older_parser_are_asked_again(self, store, media, source):
        reg = _registry(media, ServerType.PLEX)
        answer = LookupResult("ok", (Candidate(T.INTRO, 127_894, 156_824, source),))
        clients = _clients(**{source.value: answer})
        raw = {"sources": [{"id": "theintrodb", "enabled": True}], "detect": {"intro": True, "credits": False}}
        pubs = {"plex-1": ready_publisher()}
        _run(_ctx(store, reg, clients=clients, settings_raw=raw), media, pubs)
        _run(_ctx(store, reg, clients=clients, settings_raw=raw), media, pubs)
        assert len(clients[source.value].calls) == 1  # an ok answer with the current parser is never asked again
        rec = store.get_file(media)
        store.replace_evidence(rec.id, source, list(answer.candidates), version=0)
        _run(_ctx(store, reg, clients=clients, settings_raw=raw), media, pubs)
        assert len(clients[source.value].calls) == 2
        assert store.evidence_version(rec.id, source) == pipeline_lookups.PARSER_VERSIONS[source]

    @pytest.mark.parametrize("priority", [2, 3], ids=["normal", "low"])
    @pytest.mark.parametrize("stale", [Source.THEINTRODB, Source.SKIPDB], ids=lambda s: s.value)
    def test_an_older_answer_is_asked_again_even_when_it_helps_decide(self, store, media, stale, priority):
        # Stored answers that already agree would otherwise end the search before the stale one is reached.
        reg = _registry(media, ServerType.PLEX)
        clients = _clients(
            theintrodb=LookupResult("ok", (TIDB_INTRO,)),
            skipdb=LookupResult("ok", (Candidate(T.INTRO, 129_000, 157_800, Source.SKIPDB),)),
        )
        pubs = {"plex-1": ready_publisher()}
        _run(_ctx(store, reg, clients=clients, settings_raw=INTRO_ONLY), media, pubs)
        rec = store.get_file(media)
        assert store.get_decisions(rec.id)[T.INTRO].status is DecisionStatus.DECIDED
        before = {sid: len(c.calls) for sid, c in clients.items()}
        store.replace_evidence(rec.id, stale, list(clients[stale.value].result.candidates), version=0)
        ctx = _ctx(store, reg, clients=clients, settings_raw=INTRO_ONLY)
        ctx.priority = lambda: priority
        _run(ctx, media, pubs)
        after = {sid: len(c.calls) - before[sid] for sid, c in clients.items()}
        assert after == {
            "theintrodb": int(stale is Source.THEINTRODB),
            "introdb": 0,
            "skipdb": int(stale is Source.SKIPDB),
        }
        assert store.evidence_version(rec.id, stale) == pipeline_lookups.PARSER_VERSIONS[stale]

    def test_server_markers_from_an_older_reader_are_read_again(self, store, media):
        reg = _registry(media, ServerType.JELLYFIN)
        server = reg.get("jellyfin-1")
        server.get_media_segments.return_value = [
            {"Type": "Intro", "StartTicks": _ticks(24_046), "EndTicks": _ticks(114_105)}
        ]
        server.get_bridge_markers.return_value = None  # can't tell ours apart: not evidence, nothing published yet
        pubs = {"jellyfin-1": ready_publisher("jellyfin_bridge")}
        pubs["jellyfin-1"].capability.return_value = CapabilityReport(Capability.NEEDS_PLUGIN, "Install the plugin")
        _run(_ctx(store, reg, settings_raw=INTRO_DEFAULTS), media, pubs)
        server.get_bridge_markers.return_value = []
        _run(_ctx(store, reg, settings_raw=INTRO_DEFAULTS), media, pubs)
        _run(_ctx(store, reg, settings_raw=INTRO_DEFAULTS), media, pubs)
        assert server.get_media_segments.call_count == 2  # stored the second time, then reused
        rec = store.get_file(media)
        stored = [c for c in store.get_evidence(rec.id) if c.origin == "jellyfin-1"]
        store.replace_evidence(rec.id, Source.SERVER_MARKERS, stored, origin="jellyfin-1", version=0)
        _run(_ctx(store, reg, settings_raw=INTRO_DEFAULTS), media, pubs)
        assert server.get_media_segments.call_count == 3
        assert store.evidence_version(rec.id, Source.SERVER_MARKERS, "jellyfin-1") == READER_VERSION

    def test_an_emby_answer_stored_before_the_own_version_check_is_read_again(self, store, media):
        # Reader version 2 stored an Emby item's markers without checking the item was this file's own version.
        reg = _registry(media, ServerType.EMBY)
        server = reg.get("emby-1")
        rec = store_file(store, media)
        old = Candidate(T.INTRO, 24_046, 114_105, Source.SERVER_MARKERS, origin="emby-1")
        store.replace_evidence(rec.id, Source.SERVER_MARKERS, [old], origin="emby-1", version=2)
        ctx = _ctx(store, reg, settings_raw=INTRO_DEFAULTS)
        assert pipeline_facts.server_markers_due(ctx, rec, "emby-1", first_read_only=True)
        _run(ctx, media, {"emby-1": ready_publisher("emby_bridge")})
        server.get_chapters_and_versions.assert_called_once_with("item-emby-1")
        assert store.evidence_version(rec.id, Source.SERVER_MARKERS, "emby-1") == READER_VERSION
        assert [c for c in store.get_evidence(rec.id) if c.origin == "emby-1"] == []

    def test_emby_markers_this_app_wrote_before_a_fresh_config_are_not_evidence(self, store, media):
        # A fresh markers.db: it was new, so nothing recorded the markers we had published to Emby. The
        # Bridge plugin's store on the server says those rows are ours; Emby's own credits start still counts.
        reg = _registry(media, ServerType.EMBY)
        server = reg.get("emby-1")
        server.get_chapter_markers.return_value = [
            {"marker_type": "IntroStart", "start_ms": 1_500, "name": ""},
            {"marker_type": "IntroEnd", "start_ms": 33_000, "name": ""},
            {"marker_type": "CreditsStart", "start_ms": 1_256_000, "name": ""},
        ]
        server.get_emby_marker_state.return_value = {
            "intro_start_ticks": 15_000_000,
            "intro_end_ticks": 330_000_000,
            "credits_start_ticks": None,
            "file_size": 1,
            "stale": False,
        }
        _run(_ctx(store, reg, settings_raw=INTRO_DEFAULTS), media, {"emby-1": ready_publisher("emby_bridge")})
        server.get_emby_marker_state.assert_called_once_with("item-emby-1", missing_route_is_empty=True)
        rec = store.get_file(media)
        assert [c for c in store.get_evidence(rec.id) if c.source is Source.SERVER_MARKERS] == [
            Candidate(T.CREDITS, 1_256_000, None, Source.SERVER_MARKERS, origin="emby-1")
        ]
        assert store.evidence_version(rec.id, Source.SERVER_MARKERS, "emby-1") == READER_VERSION >= 4

    def test_emby_markers_give_no_evidence_while_the_plugin_store_cant_be_read(self, store, media):
        # E.g. credentials that aren't an administrator's: rows of ours can't be told from Emby's, so none count, and
        # the unusable answer is asked again like any other.
        reg = _registry(media, ServerType.EMBY)
        server = reg.get("emby-1")
        server.get_chapter_markers.return_value = [{"marker_type": "CreditsStart", "start_ms": 1_256_000, "name": ""}]
        server.get_emby_marker_state.return_value = None
        _run(_ctx(store, reg, settings_raw=INTRO_DEFAULTS), media, {"emby-1": ready_publisher("emby_bridge")})
        rec = store.get_file(media)
        rows = [r for r in store.evidence_rows(rec.id) if r.origin == "emby-1"]
        assert [(r.source, r.type, r.detail) for r in rows] == [(Source.SERVER_MARKERS, None, RowState.UNUSABLE.phrase)]
        server.get_emby_marker_state.assert_called_once_with("item-emby-1", missing_route_is_empty=True)


class TestPriorMarkers:
    """``_prior_markers``: our own last-published record (``notes.sent_before``) first, else the server's own
    evidence, else neither known -- and, per case, whether the answer is ours to call a removal."""

    INTRO = Marker(MarkerType.INTRO, 41_000, 72_000, ())
    TYPED_EVIDENCE = [EvidenceRow(Source.SERVER_MARKERS, "plex-1", T.CREDITS, 1_290_000, DUR, None, "", "")]

    @pytest.mark.parametrize(
        ("sent_before", "evidence", "expected_markers", "expected_is_ours"),
        [
            (None, [], None, False),
            (None, TYPED_EVIDENCE, (Marker(T.CREDITS, 1_290_000, DUR, ()),), False),
            ((), [], (), True),
            ((), TYPED_EVIDENCE, (), True),
            ((INTRO,), [], (INTRO,), True),
            ((INTRO,), TYPED_EVIDENCE, (INTRO,), True),
        ],
        ids=["none-no-evidence", "none-typed-evidence", "empty-no-evidence", "empty-typed-evidence",
             "markers-no-evidence", "markers-typed-evidence"],
    )  # fmt: skip
    def test_the_matrix(self, sent_before, evidence, expected_markers, expected_is_ours):
        notes = RunNotes(sent_before={"plex-1": sent_before})
        assert pipeline_log._prior_markers(notes, evidence, "plex-1") == (expected_markers, expected_is_ours)

    def test_no_notes_falls_back_to_evidence(self):
        assert pipeline_log._prior_markers(None, self.TYPED_EVIDENCE, "plex-1") == (
            (Marker(T.CREDITS, 1_290_000, DUR, ()),),
            False,
        )


class TestDecideRulesVersion:
    """A file decided under older rules (``decide.DECIDE_RULES_VERSION``) is decided again by its next run from the
    stored answers, asking nothing already answered, and records the rules it was decided under, as every run that
    decides a file does."""

    SKIPDB_ONLY = {"sources": [{"id": "skipdb", "enabled": True}], "detect": {"intro": True, "credits": False}}

    def _settings(self):
        return load_global(validate_global(self.SKIPDB_ONLY, None)[0])

    def test_a_run_records_the_rules_it_decided_under(self, store, media):
        _run(
            _ctx(store, _registry(media, ServerType.PLEX)),
            media,
            {"plex-1": ready_publisher()},
            probe=_probe(CHAPTERS_BOTH),
        )

        assert store.version_rerun(store.get_file(media).id, DECIDE_RULES) == DECIDE_RULES_VERSION

    SKIPDB_AND_THEINTRODB = {
        "sources": [{"id": "skipdb", "enabled": True}, {"id": "theintrodb", "enabled": True}],
        "detect": {"intro": True, "credits": False},
    }
    SKIPDB_INTRO = Candidate(T.INTRO, 127_894, 156_824, Source.SKIPDB)
    SKIPDB_MARKER = Marker(T.INTRO, 127_894, 156_824, ("skipdb",))
    # TheIntroDB's intro of another stretch: a second opinion that contradicts the SkipDB one.
    OTHER_INTRO = Candidate(T.INTRO, 300_000, 330_000, Source.THEINTRODB)

    def _publish_under_older_rules(self, store, media, monkeypatch, plex, clients, *, published=True):
        """A lone SkipDB intro decided and published by the rules before version 1, which let SkipDB decide alone."""
        reg = _registry(media, ServerType.PLEX)
        with monkeypatch.context() as older:
            older.setattr(decide_sources, "AGREEMENT_ONLY", decide_sources.AGREEMENT_ONLY - {Source.SKIPDB})
            if not published:
                plex.capability.return_value = CapabilityReport(Capability.UNREACHABLE, "Plex is down")
            out = self._run_with_skipdb(store, reg, plex, clients)
            plex.capability.return_value = CapabilityReport(Capability.READY, "ok")
        rec = store.get_file(media)
        store.record_version_reruns([(media, DECIDE_RULES, DECIDE_RULES_VERSION - 1)])
        assert store.get_markers(rec.id) == {T.INTRO: (self.SKIPDB_MARKER,)}
        assert out.outcome_key == (FileOutcome.PUBLISHED.value if published else FileOutcome.SKIPPED.value)
        return reg, rec

    @pytest.fixture(autouse=True)
    def _media_path(self, media):
        self.media = media

    def _run_with_skipdb(self, store, reg, plex, clients, settings_raw=None):
        ctx = _ctx(store, reg, clients=clients, settings_raw=settings_raw or self.SKIPDB_ONLY)
        return _run(ctx, self.media, {"plex-1": plex})[0]

    def test_a_lone_skipdb_intro_published_before_the_rule_change_is_kept(
        self, store, media, monkeypatch, loguru_caplog, every_file_logged
    ):
        # SkipDB needs a second source for new decisions, but a re-decide that only the rule
        # change causes doesn't pull an intro users already see (on arm64 no season audio would ever confirm it).
        plex = ready_publisher()
        clients = _clients(skipdb=LookupResult("ok", (self.SKIPDB_INTRO,)))
        reg, rec = self._publish_under_older_rules(store, media, monkeypatch, plex, clients)
        assert store.version_rerun(rec.id, DECIDE_RULES) == DECIDE_RULES_VERSION - 1

        out = self._run_with_skipdb(store, reg, plex, clients)

        decision = store.get_decisions(rec.id)[T.INTRO]
        assert decision.status is DecisionStatus.DECIDED
        assert decision.reason.startswith("kept: published before a rule change")
        assert store.get_markers(rec.id) == {T.INTRO: (self.SKIPDB_MARKER,)}
        assert out.outcome_key == FileOutcome.UP_TO_DATE.value
        assert all(c.args[1] != [] for c in plex.write.call_args_list)  # never taken off Plex
        assert _state(store, media, "plex-1").markers == (self.SKIPDB_MARKER,)
        assert "kept: published before a rule change" in loguru_caplog.text
        assert len(clients["skipdb"].calls) == 1  # decided from the stored answer, not asked again
        assert store.version_rerun(rec.id, DECIDE_RULES) == DECIDE_RULES_VERSION

        # Later runs, under today's rules all along, keep it too.
        assert self._run_with_skipdb(store, reg, plex, clients).outcome_key == FileOutcome.UP_TO_DATE.value
        assert store.get_markers(rec.id) == {T.INTRO: (self.SKIPDB_MARKER,)}

    @pytest.mark.parametrize(
        ("audio", "compared", "outcome"),
        [([], True, "goes"), ([(128_000, 157_000)], True, "agrees"), ([], False, "kept")],
        ids=["nothing", "agrees", "nothing-with-no-other-episode"],
    )
    def test_a_lone_skipdb_intro_goes_once_season_audio_read_the_file_without_agreeing(
        self, store, media, monkeypatch, audio, compared, outcome
    ):
        # The keep is for installs with nothing that
        # reads the file to check a lone online answer. Where season audio read it and found nothing to agree, it goes;
        # season audio with no other episode to compare (``LocalDetectorSpec.compared``) checked nothing, so it stays.
        plex = ready_publisher()
        clients = _clients(skipdb=LookupResult("ok", (self.SKIPDB_INTRO,)))
        reg, rec = self._publish_under_older_rules(store, media, monkeypatch, plex, clients)
        reads = []

        def season_audio(file, **kwargs):
            reads.append(file.canonical_path)
            return detector_answer(*(Candidate(T.INTRO, s, e, Source.SEASON_AUDIO) for s, e in audio))

        spec = pipeline_context.LocalDetectorSpec(
            source=Source.SEASON_AUDIO,
            types=frozenset({T.INTRO}),
            detect=season_audio,
            stores=frozenset({Source.SEASON_AUDIO, Source.SEASON_AUDIO_PREVIOUS}),
            needs_worker=lambda file, ctx: False,
            compared=lambda file, ctx: compared,
        )
        with_audio = {**self.SKIPDB_ONLY, "sources": [{"id": "skipdb", "enabled": True},
                                                      {"id": "season_audio", "enabled": True}]}  # fmt: skip
        ctx = _ctx(store, reg, clients=clients, settings_raw=with_audio, detectors=(spec,))
        _run(ctx, media, {"plex-1": plex})

        assert reads == [media]
        decision = store.get_decisions(rec.id)[T.INTRO]
        if outcome == "kept":
            assert decision.status is DecisionStatus.DECIDED
            assert decision.reason.startswith("kept: published before a rule change")
            assert store.get_markers(rec.id) == {T.INTRO: (self.SKIPDB_MARKER,)}
            assert all(c.args[1] != [] for c in plex.write.call_args_list)
        elif outcome == "agrees":
            # Agreeing, season audio makes SkipDB's intro a decision of today's rules: no keep needed.
            assert (decision.status, decision.reason) == (DecisionStatus.DECIDED, "sources agree: skipdb, season_audio")
            assert store.get_markers(rec.id)[T.INTRO][0] == Marker(
                T.INTRO, 128_000, 156_824, ("skipdb", "season_audio")
            )
        else:
            assert (decision.status, decision.reason) == (
                DecisionStatus.NO_EVIDENCE,
                "only SkipDB has the intro; an online answer needs a check against the file",
            )
            assert store.get_markers(rec.id) == {}
            assert plex.write.call_args.args == ("item-plex-1", [])

    def test_a_nothing_due_again_whose_read_fails_checks_nothing(self, store, media, monkeypatch):
        # Season audio stored "nothing" with no other episode to compare (kept). A sibling fingerprinted later makes
        # that answer due and "compared" say yes; the read again fails. The old "nothing" is no verdict on the file, so
        # the intro stays (2026-09-28 review of the carry-over's read_by, which shares ``pipeline_currency._read_now``).
        plex = ready_publisher()
        clients = _clients(skipdb=LookupResult("ok", (self.SKIPDB_INTRO,)))
        reg, rec = self._publish_under_older_rules(store, media, monkeypatch, plex, clients)
        answers = [[], pipeline_context.DetectorUnavailableError("a stalled mount")]
        state = {"compared": False, "due": False}

        def season_audio(file, **kwargs):
            answer = answers.pop(0)
            if isinstance(answer, BaseException):
                raise answer
            return detector_answer(*answer)

        spec = pipeline_context.LocalDetectorSpec(
            source=Source.SEASON_AUDIO,
            types=frozenset({T.INTRO}),
            detect=season_audio,
            stores=frozenset({Source.SEASON_AUDIO, Source.SEASON_AUDIO_PREVIOUS}),
            needs_worker=lambda file, ctx: False,
            compared=lambda file, ctx: state["compared"],
            due=lambda file, ctx: state["due"],
        )
        with_audio = {**self.SKIPDB_ONLY, "sources": [{"id": "skipdb", "enabled": True},
                                                      {"id": "season_audio", "enabled": True}]}  # fmt: skip
        _run(_ctx(store, reg, clients=clients, settings_raw=with_audio, detectors=(spec,)), media, {"plex-1": plex})
        assert store.get_markers(rec.id) == {T.INTRO: (self.SKIPDB_MARKER,)}
        assert store.evidence_fetched_at(rec.id, Source.SEASON_AUDIO) is not None

        state.update(compared=True, due=True)
        _run(_ctx(store, reg, clients=clients, settings_raw=with_audio, detectors=(spec,)), media, {"plex-1": plex})

        assert answers == []  # read again, and it failed
        decision = store.get_decisions(rec.id)[T.INTRO]
        assert decision.reason.startswith("kept: published before a rule change")
        assert store.get_markers(rec.id) == {T.INTRO: (self.SKIPDB_MARKER,)}
        assert all(c.args[1] != [] for c in plex.write.call_args_list)

    @pytest.mark.parametrize("arrives", ["with-the-rule-change", "on-a-later-run"])
    def test_new_evidence_that_contradicts_the_kept_intro_replaces_it(self, store, media, monkeypatch, arrives):
        plex = ready_publisher()
        clients = _clients(
            skipdb=LookupResult("ok", (self.SKIPDB_INTRO,)), theintrodb=LookupResult("ok", (self.OTHER_INTRO,))
        )
        reg, rec = self._publish_under_older_rules(store, media, monkeypatch, plex, clients)
        if arrives == "on-a-later-run":
            self._run_with_skipdb(store, reg, plex, clients)
            assert store.get_markers(rec.id) == {T.INTRO: (self.SKIPDB_MARKER,)}

        out = self._run_with_skipdb(store, reg, plex, clients, settings_raw=self.SKIPDB_AND_THEINTRODB)

        assert len(clients["theintrodb"].calls) == 1
        decision = store.get_decisions(rec.id)[T.INTRO]
        assert (decision.status, decision.reason) == (
            DecisionStatus.NO_EVIDENCE,
            "sources disagree: IntroDB/TheIntroDB, SkipDB",
        )
        assert store.get_markers(rec.id) == {}
        assert plex.write.call_args.args == ("item-plex-1", [])  # the SkipDB intro comes off
        assert out.publisher_rows[0]["status"] == ServerStatus.WRITTEN.value

    def test_a_changed_answer_from_the_source_it_rests_on_replaces_it(self, store, media, monkeypatch):
        # SkipDB's own entry moved: the published intro no longer has the answer it was decided from.
        plex = ready_publisher()
        clients = _clients(skipdb=LookupResult("ok", (self.SKIPDB_INTRO,)))
        reg, rec = self._publish_under_older_rules(store, media, monkeypatch, plex, clients)
        store.replace_evidence(
            rec.id,
            Source.SKIPDB,
            [Candidate(T.INTRO, 200_000, 230_000, Source.SKIPDB)],
            version=pipeline_lookups.PARSER_VERSIONS[Source.SKIPDB],
        )

        self._run_with_skipdb(store, reg, plex, clients)

        decision = store.get_decisions(rec.id)[T.INTRO]
        assert decision.status is DecisionStatus.NO_EVIDENCE
        assert (decision.proposed_start_ms, decision.proposed_end_ms) == (200_000, 230_000)
        assert store.get_markers(rec.id) == {}
        assert plex.write.call_args.args == ("item-plex-1", [])

    def test_an_intro_no_server_was_sent_before_the_rule_change_isnt_kept(self, store, media, monkeypatch):
        plex = ready_publisher()
        clients = _clients(skipdb=LookupResult("ok", (self.SKIPDB_INTRO,)))
        reg, rec = self._publish_under_older_rules(store, media, monkeypatch, plex, clients, published=False)

        self._run_with_skipdb(store, reg, plex, clients)

        decision = store.get_decisions(rec.id)[T.INTRO]
        assert decision.status is DecisionStatus.NO_EVIDENCE
        assert not decision.reason.startswith("kept")
        assert store.get_markers(rec.id) == {}

    def test_a_kept_intro_whose_source_is_turned_off_is_withdrawn(self, store, media, monkeypatch):
        plex = ready_publisher()
        clients = _clients(skipdb=LookupResult("ok", (self.SKIPDB_INTRO,)))
        reg, rec = self._publish_under_older_rules(store, media, monkeypatch, plex, clients)
        self._run_with_skipdb(store, reg, plex, clients)

        skipdb_off = {**self.SKIPDB_ONLY, "sources": [{"id": "skipdb", "enabled": False}]}
        self._run_with_skipdb(store, reg, plex, clients, settings_raw=skipdb_off)

        assert store.get_markers(rec.id) == {}
        assert plex.write.call_args.args == ("item-plex-1", [])

    def test_an_answer_that_disagreed_before_the_rule_change_and_is_only_stored_again_doesnt_replace_it(
        self, store, media, monkeypatch
    ):
        # The older rules decided SkipDB's intro beside TheIntroDB's other one. The rule change leaves the type in
        # review, and the intro stays; a forced run then stores both answers again, unchanged: nothing new contradicts
        # it.
        reg = _registry(media, ServerType.PLEX)
        plex = ready_publisher()
        clients = _clients(
            skipdb=LookupResult("ok", (self.SKIPDB_INTRO,)), theintrodb=LookupResult("ok", (self.OTHER_INTRO,))
        )
        real_decide = decide_mod

        def older_rules(candidates, dctx, locked, **kwargs):
            out = real_decide(candidates, dctx, locked, **kwargs)
            if {c.source for c in candidates} < {Source.SKIPDB, Source.THEINTRODB}:
                return out  # both are asked and stored before the older rules decide
            decided = decide_model.TypeDecision(
                T.INTRO, DecisionStatus.DECIDED, (self.SKIPDB_MARKER,), None, "single source"
            )
            return {**out, T.INTRO: decided}

        def run(**kw):
            ctx = _ctx(store, reg, clients=clients, settings_raw=self.SKIPDB_AND_THEINTRODB, **kw)
            return _run(ctx, media, {"plex-1": plex})[0]

        with patch.object(intro_passes, "decide", older_rules):
            run()
        rec = store.get_file(media)
        store.record_version_reruns([(media, DECIDE_RULES, DECIDE_RULES_VERSION - 1)])
        run()
        assert store.get_markers(rec.id) == {T.INTRO: (self.SKIPDB_MARKER,)}

        run(force=True)

        assert [len(c.calls) for c in (clients["skipdb"], clients["theintrodb"])] == [2, 2]
        assert store.get_decisions(rec.id)[T.INTRO].reason.startswith("kept: published before a rule change")
        assert store.get_markers(rec.id) == {T.INTRO: (self.SKIPDB_MARKER,)}
        assert all(c.args[1] != [] for c in plex.write.call_args_list)

    def test_an_intro_whose_last_times_never_reached_a_server_isnt_kept(self, store, media, monkeypatch):
        # Plex shows the intro the older rules first sent; they then moved it and that write failed, so the times the
        # rule change would keep were never shown anywhere.
        plex = ready_publisher()
        clients = _clients(skipdb=LookupResult("ok", (self.SKIPDB_INTRO,)))
        reg, rec = self._publish_under_older_rules(store, media, monkeypatch, plex, clients)
        moved = Marker(T.INTRO, 200_000, 230_000, ("skipdb",))
        store.replace_evidence(
            rec.id,
            Source.SKIPDB,
            [Candidate(T.INTRO, 200_000, 230_000, Source.SKIPDB)],
            version=pipeline_lookups.PARSER_VERSIONS[Source.SKIPDB],
        )
        store.save_decisions(
            rec.id,
            {
                T.INTRO: decide_model.TypeDecision(
                    T.INTRO, DecisionStatus.DECIDED, (moved,), None, "single source (skipdb)"
                )
            },
            settings_fingerprint=self._settings().detection_fingerprint(),
        )
        assert _state(store, media, "plex-1").markers == (self.SKIPDB_MARKER,)

        self._run_with_skipdb(store, reg, plex, clients)

        decision = store.get_decisions(rec.id)[T.INTRO]
        assert decision.status is DecisionStatus.NO_EVIDENCE
        assert not decision.reason.startswith("kept")
        assert store.get_markers(rec.id) == {}

    def test_a_new_file_with_a_lone_skipdb_intro_gets_nothing(self, store, media):
        plex = ready_publisher()
        clients = _clients(skipdb=LookupResult("ok", (self.SKIPDB_INTRO,)))
        reg = _registry(media, ServerType.PLEX)

        out = self._run_with_skipdb(store, reg, plex, clients)

        rec = store.get_file(media)
        decision = store.get_decisions(rec.id)[T.INTRO]
        assert (decision.status, decision.reason) == (
            DecisionStatus.NO_EVIDENCE,
            "only SkipDB has the intro; an online answer needs a check against the file",
        )
        assert store.get_markers(rec.id) == {}
        assert out.outcome_key == FileOutcome.NO_MARKERS.value

    def test_a_rule_change_that_decides_a_different_answer_updates_the_marker(self, store, media, monkeypatch):
        # The older rules decided the Intro chapter somewhere else; today's decide the chapter as it is.
        reg = _registry(media, ServerType.PLEX)
        plex = ready_publisher()
        older_intro = Marker(T.INTRO, 100_000, 130_000, ("chapters",))
        real_decide = decide_mod

        def older_rules(candidates, dctx, locked, **kwargs):
            out = real_decide(candidates, dctx, locked, **kwargs)
            return {
                **out,
                T.INTRO: decide_model.TypeDecision(T.INTRO, DecisionStatus.DECIDED, (older_intro,), None, "chapters"),
            }

        ctx_raw = {"sources": [{"id": "chapters", "enabled": True}], "detect": {"intro": True, "credits": False}}
        with patch.object(intro_passes, "decide", older_rules):
            _run(_ctx(store, reg, settings_raw=ctx_raw), media, {"plex-1": plex}, probe=_probe(CHAPTERS_BOTH))
        rec = store.get_file(media)
        assert store.get_markers(rec.id) == {T.INTRO: (older_intro,)}
        store.record_version_reruns([(media, DECIDE_RULES, DECIDE_RULES_VERSION - 1)])

        out, _ = _run(_ctx(store, reg, settings_raw=ctx_raw), media, {"plex-1": plex}, probe=_probe(CHAPTERS_BOTH))

        assert store.get_markers(rec.id) == {T.INTRO: (INTRO_CH,)}
        assert not store.get_decisions(rec.id)[T.INTRO].reason.startswith("kept")
        assert plex.write.call_args.args[1] == [INTRO_CH]
        assert out.outcome_key == FileOutcome.PUBLISHED.value


NO_INTRO_CHAPTER = (Chapter(0, 200_000, "Chapter 1"), Chapter(200_000, None, "Chapter 2"))


LATE_INTRO_CHAPTER = (
    Chapter(0, 150_000, "Chapter 1"),
    Chapter(150_000, 180_000, "Intro"),
    Chapter(180_000, None, "Chapter 2"),
)


class TestForce:
    """A forced re-detect gathers every source, and every run decides from everything stored."""

    def test_forced_and_normal_runs_agree_so_markers_never_flip(self, store, media):
        # Two agreeing online sources published 61–90 s; a newer chapter rule finds an "Intro" chapter at 150–180 s.
        reg = _registry(media, ServerType.JELLYFIN)
        jf = ready_publisher("jellyfin_bridge")
        clients = _clients(
            theintrodb=LookupResult("ok", (Candidate(T.INTRO, 60_000, 90_000, Source.THEINTRODB),)),
            skipdb=LookupResult("ok", (Candidate(T.INTRO, 61_000, 91_000, Source.SKIPDB),)),
        )
        runs = []
        for force, chapters in (
            (False, NO_INTRO_CHAPTER),
            (True, LATE_INTRO_CHAPTER),
            (False, LATE_INTRO_CHAPTER),
            (True, LATE_INTRO_CHAPTER),
            (False, LATE_INTRO_CHAPTER),
        ):
            ctx = _ctx(store, reg, settings_raw=INTRO_ONLY, clients=clients, force=force)
            _run(ctx, media, {"jellyfin-1": jf}, probe=_probe(chapters))
            rec = store.get_file(media)
            decision = store.get_decisions(rec.id)[T.INTRO]
            runs.append(
                (
                    (decision.status, decision.reason, decision.proposed_start_ms),
                    _state(store, media, "jellyfin-1").markers,
                )
            )
        first_shown = runs[0][1]
        assert [(m.start_ms, m.end_ms) for m in first_shown] == [(61_000, 90_000)]
        assert runs[1][0][0] is DecisionStatus.NO_EVIDENCE and runs[1][1] == ()  # two agreeing sources contradict it
        assert runs[1][0][1].startswith("chapters contradicted by agreeing sources: ")
        assert runs[1][0][2] == 150_000  # the chapter is still the closest answer
        assert runs[2:] == [runs[1]] * 3  # later forced and normal runs keep the same decision
        assert jf.write.call_count == 2  # the publish, then its removal; never again
        assert [len(c.calls) for c in clients.values()] == [3, 3, 3]  # run 1 and both forced runs ask every source

    @pytest.mark.parametrize("stype", [ServerType.PLEX, ServerType.JELLYFIN], ids=lambda t: t.value)
    def test_forced_run_writes_again_and_reports_up_to_date_when_nothing_changed(self, store, media, stype):
        reg = _registry(media, stype)
        sid = f"{stype.value}-1"
        pub = ready_publisher_for(stype)
        _run(_ctx(store, reg), media, {sid: pub}, probe=_probe(CHAPTERS_BOTH))
        _run(_ctx(store, reg), media, {sid: pub})
        assert pub.write.call_count == 1
        before = _state(store, media, sid)
        out, _ = _run(_ctx(store, reg, force=True), media, {sid: pub}, probe=_probe(CHAPTERS_BOTH))
        assert pub.write.call_count == 2
        assert pub.write.call_args.args == (f"item-{sid}", [INTRO_CH, CREDITS_CH])
        assert pub.write.call_args.kwargs == {
            "previous": [INTRO_CH, CREDITS_CH],
            "own_previous": None,
            "duration_ms": DUR,
            "canonical_path": media,
            "kept_types": frozenset(),
            "limits": EPISODE_LIMITS,
        }
        assert out.outcome_key == FileOutcome.UP_TO_DATE.value
        assert out.publisher_rows[0]["status"] == ServerStatus.UP_TO_DATE.value
        assert _state(store, media, sid) == before

    def test_forced_run_that_changes_the_item_is_published(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        plex = ready_publisher()
        _run(_ctx(store, reg), media, {"plex-1": plex}, probe=_probe(CHAPTERS_BOTH))
        plex.write.side_effect = lambda item_id, markers, **kw: plex.answer(
            [INTRO_CH]
        )  # the server now takes only the intro
        out, _ = _run(_ctx(store, reg, force=True), media, {"plex-1": plex}, probe=_probe(CHAPTERS_BOTH))
        assert out.outcome_key == FileOutcome.PUBLISHED.value
        plex.write.side_effect = plex.succeed
        out, _ = _run(_ctx(store, reg, force=True), media, {"plex-1": plex}, probe=_probe(CHAPTERS_BOTH))
        assert out.outcome_key == FileOutcome.PUBLISHED.value
        assert _state(store, media, "plex-1").markers == (INTRO_CH, CREDITS_CH)

    def test_forced_run_asks_every_source_even_when_chapters_decide(self, store, media):
        reg = _registry(media, ServerType.PLEX, ServerType.JELLYFIN)
        reg.configs_by_id["jellyfin-1"].markers["enabled"] = False
        clients = _clients()
        plex_server, jellyfin_server = reg.get("plex-1"), reg.get("jellyfin-1")
        for _ in range(2):
            ctx = _ctx(store, reg, clients=clients)
            ctx.priority = lambda: 3  # a Low backfill keeps TheIntroDB's budget when only chapters decide
            _run(ctx, media, {"plex-1": ready_publisher()}, probe=_probe(CHAPTERS_BOTH))
        # "No data" answers and empty servers are stored, so the second normal run asks nothing again.
        assert [len(c.calls) for c in clients.values()] == [0, 1, 1]
        assert (plex_server.get_markers.call_count, jellyfin_server.get_media_segments.call_count) == (1, 1)
        ctx = _ctx(store, reg, clients=clients, force=True)
        ctx.priority = lambda: 3
        out, _ = _run(ctx, media, {"plex-1": ready_publisher()}, probe=_probe(CHAPTERS_BOTH))
        assert [len(c.calls) for c in clients.values()] == [1, 2, 2]
        # Plex now shows our markers, so only the server we never published to is read again.
        assert (plex_server.get_markers.call_count, jellyfin_server.get_media_segments.call_count) == (1, 2)
        jellyfin_server.get_media_segments.assert_called_with("item-jellyfin-1")
        assert out.outcome_key == FileOutcome.UP_TO_DATE.value

    def test_forced_run_decides_from_the_answers_it_just_refreshed(self, store, media):
        # SkipDB withdrew its answer since the first run: the forced run must not publish from the stale agreement.
        reg = _registry(media, ServerType.JELLYFIN)
        jf = ready_publisher("jellyfin_bridge")
        clients = _clients(
            theintrodb=LookupResult("ok", (Candidate(T.INTRO, 60_000, 90_000, Source.THEINTRODB),)),
            skipdb=LookupResult("ok", (Candidate(T.INTRO, 61_000, 91_000, Source.SKIPDB),)),
        )
        _run(_ctx(store, reg, settings_raw=INTRO_ONLY, clients=clients), media, {"jellyfin-1": jf})
        assert [(m.start_ms, m.end_ms) for m in _state(store, media, "jellyfin-1").markers] == [(61_000, 90_000)]
        clients["skipdb"].result = NO_DATA
        out, _ = _run(_ctx(store, reg, settings_raw=INTRO_ONLY, clients=clients, force=True), media, {"jellyfin-1": jf})
        decision = store.get_decisions(store.get_file(media).id)[T.INTRO]
        assert (decision.status, decision.reason) == (DecisionStatus.NO_EVIDENCE, ONLINE_ALONE_REASON.format("intro"))
        assert jf.write.call_args.args == ("item-jellyfin-1", [])
        assert out.publisher_rows[0]["status"] == ServerStatus.WRITTEN.value

    def test_forced_run_with_moved_chapter_times_saves_and_publishes_them(self, store, media):
        # Same status and reason ("chapters"), different times: the stored marker must still be replaced.
        reg = _registry(media, ServerType.PLEX)
        plex = ready_publisher()
        _run(_ctx(store, reg), media, {"plex-1": plex}, probe=_probe(CHAPTERS_BOTH))
        moved = (
            Chapter(0, 130_000, "Chapter 1"),
            Chapter(130_000, 160_000, "Intro"),
            Chapter(160_000, 1_295_324, "Chapter 2"),
            Chapter(1_295_324, None, "Credits"),
        )
        _run(_ctx(store, reg, force=True), media, {"plex-1": plex}, probe=_probe(moved))
        moved_intro = Marker(T.INTRO, 130_000, 160_000, ("chapters",))
        assert store.get_markers(store.get_file(media).id)[T.INTRO][0] == moved_intro
        assert plex.write.call_args.args == ("item-plex-1", [moved_intro, CREDITS_CH])

    def test_forced_run_hands_detector_sources_to_the_worker_even_when_decided(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        detector = MagicMock(return_value=detector_answer())
        spec = LocalDetectorSpec(Source.SEASON_AUDIO, frozenset({T.INTRO}), detector)
        clients = _clients()
        ctx = _ctx(store, reg, detectors=(spec,), clients=clients, force=True)
        pubs = {"plex-1": ready_publisher()}
        assert _run(ctx, media, pubs, probe=_probe(CHAPTERS_BOTH))[0] is None
        out, probe = _run(ctx, media, pubs, stage="process")
        detector.assert_called_once()
        assert detector.call_args.args[0].canonical_path == media
        assert probe.call_count == 0 and [len(c.calls) for c in clients.values()] == [1, 1, 1]
        assert out.outcome_key == FileOutcome.PUBLISHED.value
