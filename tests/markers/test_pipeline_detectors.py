"""Local detectors in the pipeline: versioned answers, due checks, inline runs, per-source forced refresh,
follow-ups."""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator import shutdown
from media_preview_generator.marker_types import Candidate, Marker, MarkerType, Source
from media_preview_generator.markers import decide, decide_chapters, intro_passes, pipeline, pipeline_item, pipeline_log
from media_preview_generator.markers.audio import season
from media_preview_generator.markers.decide import DECIDE_RULES, DECIDE_RULES_VERSION
from media_preview_generator.markers.decide_chapters import AUDIO_OVER_CHAPTER_REASON
from media_preview_generator.markers.decide_model import DecisionStatus
from media_preview_generator.markers.decide_sources import SHARED_PART_REASON
from media_preview_generator.markers.importers import imported_detail
from media_preview_generator.markers.outcomes import FILE_BUSY, FileOutcome, ServerStatus
from media_preview_generator.markers.pipeline_context import DetectorUnavailableError, LocalDetectorSpec
from media_preview_generator.markers.sources.online import LookupResult
from media_preview_generator.media.ffprobe import Chapter
from media_preview_generator.servers.base import ServerType
from tests.helpers.waiting import wait_for
from tests.markers import pipeline_helpers
from tests.markers.fakes import ready_publisher, server_config
from tests.markers.pipeline_helpers import (
    DUR,
    INTRO_ONLY,
    TIDB_INTRO,
    _clients,
    _ctx,
    _media_root,
    _probe,
    _registry,
    _run,
    detector_answer,
    intro_sources,
    patched_publisher_for,
)
from tests.markers.store_seeds import lock_marker

T = MarkerType
AUDIO_INTRO = Candidate(T.INTRO, 126_000, 158_000, Source.SEASON_AUDIO, 1.0, "2/2")
HINT_INTRO = Candidate(T.INTRO, 126_000, 158_000, Source.SEASON_AUDIO_PREVIOUS, 1.0, "4/4")
TEXT_CREDITS = Candidate(T.CREDITS, 1_300_000, DUR, Source.CREDITS_TEXT, 1.0, "")


def _spec(detector, **kwargs):
    return LocalDetectorSpec(Source.SEASON_AUDIO, frozenset({T.INTRO}), detector, **kwargs)


def _pubs():
    return {"plex-1": ready_publisher()}


class TestStoredAnswers:
    def test_answer_is_stored_under_each_source_with_the_detector_version(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        detector = MagicMock(return_value=detector_answer(AUDIO_INTRO, TEXT_CREDITS))
        spec = _spec(detector, stores=frozenset({Source.SEASON_AUDIO, Source.CREDITS_TEXT}), version=4)
        _run(_ctx(store, reg, detectors=(spec,), settings_raw=INTRO_ONLY), media, _pubs(), stage="process")
        rec = store.get_file(media)
        assert store.evidence_version(rec.id, Source.SEASON_AUDIO) == 4
        assert store.evidence_version(rec.id, Source.CREDITS_TEXT) == 4
        assert {AUDIO_INTRO, TEXT_CREDITS} <= set(store.get_evidence(rec.id))

    def test_empty_answer_records_nothing_there_for_every_stored_source(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        spec = _spec(
            MagicMock(return_value=detector_answer()), stores=frozenset({Source.SEASON_AUDIO, Source.CREDITS_TEXT})
        )
        _run(_ctx(store, reg, detectors=(spec,), settings_raw=INTRO_ONLY), media, _pubs(), stage="process")
        rec = store.get_file(media)
        rows = {(r.source, r.type) for r in store.evidence_rows(rec.id)}
        assert {(Source.SEASON_AUDIO, None), (Source.CREDITS_TEXT, None)} <= rows

    def test_a_current_answer_is_not_asked_again_while_the_type_stays_undecided(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        # The previous season's hint alone: it never decides, so the intro stays undecided.
        detector = MagicMock(return_value=detector_answer(HINT_INTRO))
        spec = _spec(detector, stores=frozenset({Source.SEASON_AUDIO, Source.SEASON_AUDIO_PREVIOUS}))
        ctx = _ctx(store, reg, detectors=(spec,), settings_raw=INTRO_ONLY)
        first, _ = _run(ctx, media, _pubs(), stage="process")
        second, _ = _run(ctx, media, _pubs(), stage="process")
        assert first.outcome_key == second.outcome_key == FileOutcome.NO_MARKERS.value
        decision = store.get_decisions(store.get_file(media).id)[T.INTRO]
        assert decision.status is DecisionStatus.NO_EVIDENCE
        assert (decision.proposed_start_ms, decision.proposed_end_ms) == (126_000, 158_000)
        assert detector.call_count == 1

    def test_candidates_for_a_source_it_does_not_store_are_dropped(self, store, media, loguru_caplog):
        reg = _registry(media, ServerType.PLEX)
        detector = MagicMock(return_value=detector_answer(AUDIO_INTRO, TEXT_CREDITS))
        _run(_ctx(store, reg, detectors=(_spec(detector),), settings_raw=INTRO_ONLY), media, _pubs(), stage="process")
        rec = store.get_file(media)
        assert store.get_evidence(rec.id) == [AUDIO_INTRO]
        assert store.evidence_version(rec.id, Source.CREDITS_TEXT) is None
        warnings = [r.getMessage() for r in loguru_caplog.records if r.levelname == "WARNING"]
        assert len(warnings) == 1 and "season_audio" in warnings[0] and "credits_text" in warnings[0]

    def test_stores_replaces_its_own_source_instead_of_adding_to_it(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        detector = MagicMock(return_value=detector_answer(AUDIO_INTRO, TEXT_CREDITS))
        spec = _spec(detector, stores=frozenset({Source.CREDITS_TEXT}))
        assert spec.stored_sources == frozenset({Source.CREDITS_TEXT})
        ctx = _ctx(store, reg, detectors=(spec,), settings_raw=INTRO_ONLY)
        _run(ctx, media, _pubs(), stage="process")
        rec = store.get_file(media)
        assert store.get_evidence(rec.id) == [TEXT_CREDITS]
        assert store.evidence_version(rec.id, Source.SEASON_AUDIO) is None
        assert store.evidence_version(rec.id, Source.CREDITS_TEXT) == 1
        _run(ctx, media, _pubs(), stage="process")
        assert detector.call_count == 1  # its answer is current although nothing is stored under season audio

    def test_an_answer_stored_under_only_some_of_its_sources_is_asked_again(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        detector = MagicMock(return_value=detector_answer(AUDIO_INTRO))
        spec = _spec(detector, stores=frozenset({Source.SEASON_AUDIO, Source.CREDITS_TEXT}))
        ctx = _ctx(store, reg, detectors=(spec,), settings_raw=INTRO_ONLY)
        _run(ctx, media, _pubs(), stage="process")
        rec = store.get_file(media)
        store.replace_evidence(rec.id, Source.CREDITS_TEXT, [])  # the second write never landed: no version
        _run(ctx, media, _pubs(), stage="process")
        assert detector.call_count == 2
        assert store.evidence_version(rec.id, Source.CREDITS_TEXT) == 1

    def test_a_new_detector_version_is_held_until_a_redo(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        detector = MagicMock(return_value=detector_answer(AUDIO_INTRO))
        _run(_ctx(store, reg, detectors=(_spec(detector),), settings_raw=INTRO_ONLY), media, _pubs(), stage="process")
        spec2 = _spec(detector, version=2)
        _run(_ctx(store, reg, detectors=(spec2,), settings_raw=INTRO_ONLY), media, _pubs(), stage="process")
        assert detector.call_count == 1  # an upgrade holds the older answer
        redo = _ctx(store, reg, detectors=(spec2,), settings_raw=INTRO_ONLY, redo_older=True)
        _run(redo, media, _pubs(), stage="process")
        assert detector.call_count == 2

    def test_a_redo_runs_a_new_detector_version_for_a_type_it_helped_decide(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        detector = MagicMock(return_value=detector_answer(AUDIO_INTRO))
        clients = _clients(theintrodb=LookupResult("ok", (TIDB_INTRO,)))

        def ctx_for(version):
            return _ctx(
                store,
                reg,
                detectors=(_spec(detector, version=version),),
                settings_raw=INTRO_ONLY,
                clients=clients,
                redo_older=True,
            )

        _run(ctx_for(1), media, _pubs(), stage="process")
        rec = store.get_file(media)
        assert store.get_decisions(rec.id)[T.INTRO].status is DecisionStatus.DECIDED
        out, _ = _run(ctx_for(1), media, _pubs())
        assert out.outcome_key == FileOutcome.UP_TO_DATE.value and detector.call_count == 1
        assert _run(ctx_for(2), media, _pubs())[0] is None  # the check hands the decided file to a worker
        _run(ctx_for(2), media, _pubs(), stage="process")
        assert detector.call_count == 2
        assert store.evidence_version(rec.id, Source.SEASON_AUDIO) == 2

    def test_a_type_decided_without_the_detector_does_not_run_it(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        detector = MagicMock(return_value=detector_answer())
        due = MagicMock(return_value=True)
        intro_by_two = _clients(
            theintrodb=LookupResult("ok", (TIDB_INTRO,)),
            skipdb=LookupResult("ok", (Candidate(T.INTRO, 127_500, 156_500, Source.SKIPDB),)),
        )
        ctx = _ctx(store, reg, detectors=(_spec(detector, due=due),), settings_raw=INTRO_ONLY, clients=intro_by_two)
        _run(ctx, media, _pubs(), stage="process")
        assert store.get_decisions(store.get_file(media).id)[T.INTRO].status is DecisionStatus.DECIDED
        out, _ = _run(ctx, media, _pubs())
        assert out is not None and out.outcome_key == FileOutcome.UP_TO_DATE.value
        detector.assert_not_called()
        due.assert_not_called()  # a decision made without it costs nothing more

    @pytest.mark.parametrize("skipdb_ends", [None, 171_000], ids=["it-has-nothing", "it-agrees-with-the-longer"])
    def test_a_source_after_the_two_that_share_only_a_part_is_still_asked(self, store, media, skipdb_ends):
        skipdb = (Candidate(T.INTRO, 126_000, skipdb_ends, Source.SKIPDB),) if skipdb_ends else ()
        clients = _clients(
            introdb=LookupResult("ok", (Candidate(T.INTRO, 126_000, 170_000, Source.INTRODB),)),
            skipdb=LookupResult("ok" if skipdb else "no_data", skipdb),
        )
        raw = intro_sources("season_audio", "introdb", "skipdb")
        detector = MagicMock(return_value=detector_answer(AUDIO_INTRO))
        ctx = _ctx(
            store, _registry(media, ServerType.PLEX), detectors=(_spec(detector),), settings_raw=raw, clients=clients
        )
        _run(ctx, media, _pubs(), stage="process")
        rec = store.get_file(media)
        (marker,), reason = store.get_markers(rec.id)[T.INTRO], store.get_decisions(rec.id)[T.INTRO].reason
        assert len(clients["skipdb"].calls) == 1
        if skipdb:
            assert (marker.end_ms, reason) == (170_000, "sources agree: introdb, skipdb")
        else:
            assert marker.end_ms == 158_000 and reason.startswith(SHARED_PART_REASON)

    def test_a_source_after_a_short_opening_that_shares_only_a_part_is_still_asked(self, store, media):
        named = Candidate(T.INTRO, 0, 14_000, Source.SEASON_AUDIO, 1.0, "2/2", shows_name=True)
        clients = _clients(skipdb=LookupResult("ok", (Candidate(T.INTRO, 0, 30_000, Source.SKIPDB),)))
        raw = intro_sources("season_audio", "skipdb", "theintrodb")
        detectors = (_spec(MagicMock(return_value=detector_answer(named))),)
        ctx = _ctx(store, _registry(media, ServerType.PLEX), detectors=detectors, settings_raw=raw, clients=clients)
        _run(ctx, media, _pubs(), stage="process")
        decision = store.get_decisions(store.get_file(media).id)[T.INTRO]
        assert decision.status is DecisionStatus.DECIDED and SHARED_PART_REASON in decision.reason
        assert not decision.reason.startswith(SHARED_PART_REASON)
        assert len(clients["theintrodb"].calls) == 1

    @pytest.mark.parametrize(
        ("introdb", "skipdb", "intro"),
        [
            (None, None, (48_000, 66_000)),
            ((100_000, 130_000), (100_000, 130_000), (100_000, 130_000)),
            ((40_000, 67_000), (40_000, 67_000), (40_000, 67_000)),
            (None, (100_000, 130_000), (48_000, 66_000)),
        ],
        ids=["no-other-answer", "others-agree-elsewhere", "others-start-earlier", "one-other-elsewhere"],
    )
    def test_titles_the_name_told_give_an_intro_but_never_change_one(self, store, media, introdb, skipdb, intro):
        """Too few of the season share their sound for them to outweigh what the other sources agree on."""
        found = {"introdb": introdb, "skipdb": skipdb}
        clients = _clients(
            **{
                name: LookupResult("ok", (Candidate(T.INTRO, *span, Source(name)),))
                for name, span in found.items()
                if span
            }
        )
        raw = intro_sources("introdb", "skipdb", "season_audio")
        named = Candidate(T.INTRO, 48_000, 66_000, Source.SEASON_AUDIO, 0.375, "3/8", shows_name=True)
        detectors = (_spec(MagicMock(return_value=detector_answer(named))),)
        ctx = _ctx(store, _registry(media, ServerType.PLEX), detectors=detectors, settings_raw=raw, clients=clients)
        _run(ctx, media, _pubs(), stage="process")
        rec = store.get_file(media)
        if named not in store.get_evidence(rec.id):  # the others decided it first; a changed season asks it too
            store.replace_evidence(rec.id, Source.SEASON_AUDIO, [named], version=1)
        decided = intro_passes.decide_from_stored(ctx, rec, frozenset({T.INTRO}))[T.INTRO]
        assert [(m.start_ms, m.end_ms) for m in decided.markers] == [intro]

    @pytest.mark.parametrize("due", [False, True], ids=["answer-current", "answer-due"])
    @pytest.mark.parametrize("answer", [AUDIO_INTRO, HINT_INTRO], ids=["season-audio", "previous-season-hint"])
    def test_a_type_decided_with_the_detectors_answer_runs_it_again_when_the_answer_is_due(
        self, store, media, answer, due
    ):
        reg = _registry(media, ServerType.PLEX)
        detector = MagicMock(return_value=detector_answer(answer))
        is_due = MagicMock(return_value=False)
        clients = _clients(theintrodb=LookupResult("ok", (TIDB_INTRO,)))
        spec = _spec(detector, stores=frozenset({Source.SEASON_AUDIO, Source.SEASON_AUDIO_PREVIOUS}), due=is_due)
        ctx = _ctx(store, reg, detectors=(spec,), settings_raw=INTRO_ONLY, clients=clients)
        _run(ctx, media, _pubs(), stage="process")
        marker = store.get_markers(store.get_file(media).id)[T.INTRO][0]
        assert marker.decided_by == ("theintrodb", answer.source.value)
        is_due.return_value = due
        out, _ = _run(ctx, media, _pubs())
        if due:
            assert out is None  # every type is decided, and still the check hands it to a worker
            _run(ctx, media, _pubs(), stage="process")
        else:
            assert out.outcome_key == FileOutcome.UP_TO_DATE.value
        assert detector.call_count == (2 if due else 1)

    def test_a_part_disagreeing_sources_share_runs_a_due_detector_again(self, store, media):
        """The marker credits only the other sources, and the detector can still give the whole of it."""
        reg, detector, is_due = (
            _registry(media, ServerType.PLEX),
            MagicMock(return_value=detector_answer()),
            MagicMock(),
        )
        is_due.return_value = False
        spans = {"theintrodb": [(120_000, 180_000)], "introdb": [(132_000, 195_000)]}
        spans["skipdb"] = [*spans["theintrodb"], *spans["introdb"]]
        clients = _clients(
            **{
                name: LookupResult("ok", tuple(Candidate(T.INTRO, *span, Source(name)) for span in found))
                for name, found in spans.items()
            }
        )
        raw = intro_sources(*spans, "season_audio")
        ctx = _ctx(store, reg, detectors=(_spec(detector, due=is_due),), settings_raw=raw, clients=clients)
        _run(ctx, media, _pubs(), stage="process")
        decision = store.get_decisions(store.get_file(media).id)[T.INTRO]
        assert decision.status is DecisionStatus.DECIDED and decide.rests_on_a_disagreement(decision.notes)
        out, _ = _run(ctx, media, _pubs(), stage="process")
        assert out.outcome_key == FileOutcome.UP_TO_DATE.value and detector.call_count == 1
        is_due.return_value = True
        _run(ctx, media, _pubs(), stage="process")
        assert detector.call_count == 2

    def test_a_locked_marker_crediting_the_detector_does_not_run_it(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        detector = MagicMock(return_value=detector_answer(AUDIO_INTRO))
        ctx = _ctx(store, reg, detectors=(_spec(detector, due=lambda _r, _c: True),), settings_raw=INTRO_ONLY)
        _run(ctx, media, _pubs(), stage="process")
        lock_marker(store, store.get_file(media).id, (Marker(T.INTRO, 126_000, 158_000, ("season_audio",)),))
        out, _ = _run(ctx, media, _pubs())
        assert out is not None and detector.call_count == 1

    def test_due_hook_runs_it_again_and_gets_the_record_and_context(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        detector = MagicMock(return_value=detector_answer(AUDIO_INTRO))
        due = MagicMock(return_value=True)
        ctx = _ctx(store, reg, detectors=(_spec(detector, due=due),), settings_raw=INTRO_ONLY)
        _run(ctx, media, _pubs(), stage="process")
        _run(ctx, media, _pubs(), stage="process")
        assert detector.call_count == 2
        rec, passed_ctx = due.call_args.args
        assert rec.canonical_path == media and passed_ctx is ctx

    def test_a_failed_read_of_the_file_fails_it_and_it_is_asked_next_run(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        detector = MagicMock(
            side_effect=[DetectorUnavailableError("ffmpeg exited 1", this_file=True), detector_answer(AUDIO_INTRO)]
        )
        ctx = _ctx(store, reg, detectors=(_spec(detector),), settings_raw=INTRO_ONLY)
        out, _ = _run(ctx, media, _pubs(), stage="process")
        rec = store.get_file(media)
        # Nothing written and the file's own read failed: the file failed, and says why (no retry job: the next run
        # reads it again anyway).
        assert out.outcome_key == FileOutcome.FAILED.value
        assert out.message.startswith("Couldn't read the intro's audio: ffmpeg exited 1; ")
        assert [(r["status"], r["message"]) for r in out.publisher_rows] == [
            (ServerStatus.FAILED.value, "Couldn't read the intro's audio: ffmpeg exited 1")
        ]
        assert store.evidence_version(rec.id, Source.SEASON_AUDIO) is None
        out, _ = _run(ctx, media, _pubs(), stage="process")
        assert detector.call_count == 2 and AUDIO_INTRO in store.get_evidence(rec.id)
        assert out.outcome_key == FileOutcome.PUBLISHED.value and "Couldn't read" not in out.message

    # Season audio stopped by something that isn't this file's read must not fail the file: one unreadable sibling
    # folder would fail a whole season and paint the job red (the false-Failed-job shape of 15753ca).
    @pytest.mark.parametrize("why", ["no ffmpeg with chromaprint", "Season 02 can't be read"])
    def test_a_detector_stopped_by_something_else_leaves_the_file_at_nothing_found(self, store, media, why):
        reg = _registry(media, ServerType.PLEX)
        detector = MagicMock(side_effect=[DetectorUnavailableError(why), detector_answer(AUDIO_INTRO)])
        ctx = _ctx(store, reg, detectors=(_spec(detector),), settings_raw=INTRO_ONLY)
        out, _ = _run(ctx, media, _pubs(), stage="process")
        rec = store.get_file(media)
        assert out.outcome_key == FileOutcome.NO_MARKERS.value
        assert out.message == "intro: none"  # the reason is on the source's line in the job log
        assert [r["status"] for r in out.publisher_rows] == [ServerStatus.NONE.value]
        assert store.evidence_version(rec.id, Source.SEASON_AUDIO) is None
        out, _ = _run(ctx, media, _pubs(), stage="process")  # asked again next run
        assert detector.call_count == 2 and out.outcome_key == FileOutcome.PUBLISHED.value

    def test_a_file_is_decided_again_after_a_detector_that_stored_nothing(self, store, media, monkeypatch):
        """What the run had read of the season is read again then, and the decision was made from it."""
        detector = MagicMock(side_effect=DetectorUnavailableError("Season 02 can't be read"))
        decide_stored = MagicMock(wraps=pipeline.decide_from_stored)
        monkeypatch.setattr(pipeline, "decide_from_stored", decide_stored)
        real, seen = pipeline._FileRun._decide, []

        def spied(run):
            stored, before = store.reads_as_of(), decide_stored.call_count
            real(run)
            seen.append((detector.called, stored, decide_stored.call_count > before))

        monkeypatch.setattr(pipeline._FileRun, "_decide", spied)
        ctx = _ctx(store, _registry(media, ServerType.PLEX), detectors=(_spec(detector),), settings_raw=INTRO_ONLY)
        _run(ctx, media, _pubs(), stage="process")
        (_, stored_before, _), (_, stored_after, decided_after) = next(
            pair for pair in zip(seen, seen[1:], strict=False) if not pair[0][0] and pair[1][0]
        )
        assert stored_before == stored_after  # nothing was stored in between
        assert decided_after

    def test_a_failed_read_beside_a_written_type_keeps_the_file_written(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        audio = _spec(MagicMock(side_effect=DetectorUnavailableError("fingerprint failed", this_file=True)))
        text = LocalDetectorSpec(
            Source.CREDITS_TEXT, frozenset({T.CREDITS}), MagicMock(return_value=detector_answer(TEXT_CREDITS))
        )
        both = {"sources": [{"id": "theintrodb", "enabled": True}], "detect": {"intro": True, "credits": True}}
        ctx = _ctx(store, reg, detectors=(audio, text), settings_raw=both)
        out, _ = _run(ctx, media, _pubs(), stage="process")
        assert out.outcome_key == FileOutcome.PUBLISHED.value
        assert out.message.endswith("; Couldn't read the intro's audio: fingerprint failed")
        assert out.message.startswith("intro: none")
        assert [r["status"] for r in out.publisher_rows] == [ServerStatus.WRITTEN.value]
        assert store.get_markers(store.get_file(media).id)[T.CREDITS][0].decided_by == ("credits_text",)

    def test_a_read_the_stop_ended_leaves_the_file_for_the_next_start(self, store, media, monkeypatch):
        """Its other marker was sent, so without this it would count as done and stay without an intro."""

        def killed(*args, **kwargs):
            monkeypatch.setattr(shutdown, "_shutting_down", True)
            raise DetectorUnavailableError("ffmpeg exited 255", this_file=True)

        text = LocalDetectorSpec(
            Source.CREDITS_TEXT, frozenset({T.CREDITS}), MagicMock(return_value=detector_answer(TEXT_CREDITS))
        )
        ctx = _ctx(
            store,
            _registry(media, ServerType.PLEX),
            detectors=(_spec(killed), text),
            settings_raw={"sources": [], "detect": {"intro": True, "credits": True}},
        )

        out, _ = _run(ctx, media, _pubs(), stage="process")

        assert [r["status"] for r in out.publisher_rows] == [ServerStatus.WRITTEN.value]
        assert out.outcome_key == FileOutcome.FAILED.value

    def test_a_file_fully_read_when_the_stop_begins_is_done(self, store, media, monkeypatch):
        monkeypatch.setattr(shutdown, "_shutting_down", True)
        audio = _spec(MagicMock(return_value=detector_answer(AUDIO_INTRO)))
        ctx = _ctx(store, _registry(media, ServerType.PLEX), detectors=(audio,), settings_raw=INTRO_ONLY)

        out, _ = _run(ctx, media, _pubs(), stage="process")

        assert out.outcome_key == FileOutcome.PUBLISHED.value


class TestWhereItRuns:
    def test_detector_that_needs_no_worker_runs_on_the_checking_thread(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        detector = MagicMock(return_value=detector_answer(AUDIO_INTRO))
        needs = MagicMock(return_value=False)
        cancel = MagicMock(return_value=False)
        ctx = _ctx(store, reg, detectors=(_spec(detector, needs_worker=needs),), settings_raw=INTRO_ONLY)
        out, _ = _run(ctx, media, _pubs(), cancel_check=cancel)
        # Season audio decides an intro alone: the file is done on the checking thread.
        assert out is not None and out.outcome_key == FileOutcome.PUBLISHED.value
        kwargs = detector.call_args.kwargs
        assert (kwargs["gpu"], kwargs["gpu_device_path"], kwargs["pause_check"]) == (None, None, None)
        assert kwargs["cancel_check"] is cancel and kwargs["ctx"] is ctx
        rec, passed_ctx = needs.call_args.args
        assert rec.canonical_path == media and passed_ctx is ctx

    @pytest.mark.parametrize("needs_worker", [None, lambda _r, _c: True], ids=["unset", "says-yes"])
    def test_detector_that_needs_a_worker_defers_the_check(self, store, media, needs_worker):
        reg = _registry(media, ServerType.PLEX)
        detector = MagicMock(return_value=detector_answer(AUDIO_INTRO))
        ctx = _ctx(store, reg, detectors=(_spec(detector, needs_worker=needs_worker),), settings_raw=INTRO_ONLY)
        assert _run(ctx, media, _pubs())[0] is None
        detector.assert_not_called()

    def test_check_defers_when_any_pending_detector_needs_a_worker(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        inline, worker = MagicMock(return_value=detector_answer()), MagicMock(return_value=detector_answer())
        specs = (
            _spec(inline, needs_worker=lambda _r, _c: False),
            _spec(worker, stores=frozenset({Source.CREDITS_TEXT})),
        )
        out, _ = _run(_ctx(store, reg, detectors=specs, settings_raw=INTRO_ONLY), media, _pubs())
        assert out is None
        inline.assert_not_called()
        worker.assert_not_called()


class TestWhatTheWorkerHandsTheDetector:
    """The worker stage hands a detector the worker's own ffmpeg threads and fallback flag, and the pause that freezes
    running work: everything paused or the job's schedule's stop time (``PipelineContext.freeze_check``), never the
    job's own pause, which lets the running file finish."""

    def test_the_freeze_check_the_threads_and_the_fallback_flag_reach_the_detector(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        detector = MagicMock(return_value=detector_answer(AUDIO_INTRO))
        ctx = _ctx(store, reg, detectors=(_spec(detector),), settings_raw=INTRO_ONLY)
        ctx.freeze_check = MagicMock(return_value=False)
        flag = MagicMock()
        _run(ctx, media, _pubs(), stage="process", gpu="NVIDIA", gpu_device_path="cuda:0", ffmpeg_threads=3,
             fallback_callback=flag, pause_check=MagicMock(return_value=True))  # fmt: skip
        kwargs = detector.call_args.kwargs
        assert kwargs["pause_check"] is ctx.freeze_check  # the job's own pause (True here) never reaches it
        assert (kwargs["gpu"], kwargs["gpu_device_path"], kwargs["ffmpeg_threads"]) == ("NVIDIA", "cuda:0", 3)
        # The pipeline keeps the reason for the file's job log line, and the worker row still hears of it.
        kwargs["fallback_callback"]("decoded a.mkv on the CPU: the GPU decoded no frames")
        flag.assert_called_once_with("decoded a.mkv on the CPU: the GPU decoded no frames")

    def test_a_cpu_worker_hands_no_thread_cap(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        detector = MagicMock(return_value=detector_answer(AUDIO_INTRO))
        ctx = _ctx(store, reg, detectors=(_spec(detector),), settings_raw=INTRO_ONLY)
        _run(ctx, media, _pubs(), stage="process", gpu=None, gpu_device_path=None, ffmpeg_threads=None)
        kwargs = detector.call_args.kwargs
        assert (kwargs["gpu"], kwargs["ffmpeg_threads"], kwargs["pause_check"]) == (None, None, None)

    def test_a_detector_on_the_checking_thread_is_never_frozen(self, store, media):
        # A checking thread isn't a worker (no GPU, no threads to cap, no row), and its detector runs are the cheap ones
        # (a season step from cached fingerprints): a job frozen by its schedule's stop time must not keep them, or its
        # frozen checks would hold the kind's whole share of checking threads from every other job until the next
        # start.
        reg = _registry(media, ServerType.PLEX)
        detector = MagicMock(return_value=detector_answer(AUDIO_INTRO))
        ctx = _ctx(store, reg, detectors=(_spec(detector, needs_worker=lambda _r, _c: False),), settings_raw=INTRO_ONLY)
        ctx.freeze_check = MagicMock(return_value=True)  # the job's schedule's stop time has passed
        out, _ = _run(ctx, media, _pubs())
        assert out is not None
        kwargs = detector.call_args.kwargs
        assert (kwargs["gpu"], kwargs["ffmpeg_threads"], kwargs["fallback_callback"]) == (None, None, None)
        assert kwargs["pause_check"] is None

    # Only a worker waits: the checking stage hands a file another job runs to a worker at once
    # (test_pipeline_concurrency's test_the_checking_stage_hands_a_file_another_job_runs_to_a_worker_without_waiting).
    def test_a_cancel_ends_the_wait_for_another_jobs_run_of_the_file(self, store, media):
        # Another job's run holds the file; one frozen by its schedule's stop time holds it until the next start.
        reg = _registry(media, ServerType.PLEX)
        detector = MagicMock(return_value=detector_answer(AUDIO_INTRO))
        ctx = _ctx(store, reg, detectors=(_spec(detector),), settings_raw=INTRO_ONLY)
        holding, release, cancelled, let_go = (threading.Event() for _ in range(4))

        def other_job():
            with pipeline_item.PATH_LOCKS.hold(media):
                holding.set()
                release.wait(10)
                let_go.set()

        holder = threading.Thread(target=other_job, daemon=True)
        holder.start()
        try:
            assert holding.wait(5)
            threading.Timer(0.2, cancelled.set).start()
            out, _ = _run(ctx, media, _pubs(), stage="process", cancel_check=cancelled.is_set)
            assert not let_go.is_set()  # the wait ended while the other job still held the file
        finally:
            release.set()
            holder.join(5)
        assert (out.outcome_key, out.message) == (FileOutcome.FAILED.value, "cancelled by user")
        detector.assert_not_called()
        assert media not in pipeline_item.PATH_LOCKS._locks


class TestForcedRefresh:
    def test_forced_run_reads_markers_on_servers_again_in_the_worker_stage(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        root = _media_root(media)
        reg.configs_by_id["jellyfin-1"] = server_config(
            "jellyfin-1", ServerType.JELLYFIN, root=root, markers={"enabled": False, "library_ids": None}
        )
        detector = MagicMock(return_value=detector_answer())
        spec = _spec(detector, due=lambda _r, _c: False)
        _run(_ctx(store, reg, detectors=(spec,), settings_raw=INTRO_ONLY), media, _pubs(), stage="process")
        reads = reg.get("jellyfin-1").get_media_segments
        assert reads.call_count == 1
        forced = _ctx(store, reg, detectors=(spec,), settings_raw=INTRO_ONLY, force=True)
        assert _run(forced, media, _pubs())[0] is None  # handed to a worker at season audio, before server markers
        _run(forced, media, _pubs(), stage="process")
        assert reads.call_count == 2
        assert detector.call_count == 2  # its stored answer was current, and the forced worker stage still ran it

    def test_forced_check_that_fails_before_storing_chapters_reads_them_again_on_the_worker(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        spec = _spec(MagicMock(return_value=detector_answer()))
        _run(_ctx(store, reg, detectors=(spec,), settings_raw=INTRO_ONLY), media, _pubs(), stage="process")
        forced = _ctx(store, reg, detectors=(spec,), settings_raw=INTRO_ONLY, force=True)
        with patch.object(store, "upsert_file", side_effect=RuntimeError("database is locked")):
            with pytest.raises(RuntimeError):
                _run(forced, media, _pubs())
        _, probe = _run(forced, media, _pubs(), stage="process")
        assert probe.call_count == 1

    def test_forced_run_with_chapters_turned_off_does_not_probe_again_on_the_worker(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        raw = {**INTRO_ONLY, "sources": [{"id": "chapters", "enabled": False}, {"id": "theintrodb", "enabled": True}]}
        forced = _ctx(
            store, reg, detectors=(_spec(MagicMock(return_value=detector_answer())),), settings_raw=raw, force=True
        )
        assert "chapters" not in forced.settings.ordered_enabled_sources()
        first, probe = _run(forced, media, _pubs())
        assert first is None and probe.call_count == 1
        _, probe = _run(forced, media, _pubs(), stage="process")
        assert probe.call_count == 0

    def test_forced_run_does_not_run_a_detector_the_checking_thread_ran_again_on_the_worker(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        inline, worker = MagicMock(return_value=detector_answer(AUDIO_INTRO)), MagicMock(return_value=detector_answer())
        specs = (
            _spec(inline, needs_worker=lambda _r, _c: False),
            LocalDetectorSpec(Source.CREDITS_TEXT, frozenset({T.CREDITS}), worker),
        )
        forced = _ctx(store, reg, detectors=specs, force=True)
        assert _run(forced, media, _pubs())[0] is None  # season audio ran here; credit text needs a worker
        assert (inline.call_count, worker.call_count) == (1, 0)
        _run(forced, media, _pubs(), stage="process", gpu="NVIDIA", gpu_device_path="cuda:0")
        assert (inline.call_count, worker.call_count) == (1, 1)
        assert (worker.call_args.kwargs["gpu"], worker.call_args.kwargs["gpu_device_path"]) == ("NVIDIA", "cuda:0")

    def test_forced_worker_stage_runs_an_inline_detector_again_when_its_answer_turned_due(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        inline, worker = MagicMock(return_value=detector_answer(AUDIO_INTRO)), MagicMock(return_value=detector_answer())
        specs = (
            _spec(inline, needs_worker=lambda _r, _c: False, due=lambda _r, _c: True),
            LocalDetectorSpec(Source.CREDITS_TEXT, frozenset({T.CREDITS}), worker),
        )
        clients = _clients(theintrodb=LookupResult("ok", (TIDB_INTRO,)))
        forced = _ctx(store, reg, detectors=specs, clients=clients, force=True)
        assert _run(forced, media, _pubs())[0] is None
        _run(forced, media, _pubs(), stage="process")
        assert store.get_decisions(store.get_file(media).id)[T.INTRO].status is DecisionStatus.DECIDED
        assert (inline.call_count, worker.call_count) == (2, 1)  # the intro was decided when the worker started

    def test_a_forced_job_forgets_what_it_refreshed_for_a_file_once_the_file_is_done(self, store, media):
        # A library-wide forced job must not keep an entry for every file it ran; a handed-off file keeps its own
        # until the worker stage has used it.
        reg = _registry(media, ServerType.PLEX)
        forced = _ctx(
            store,
            reg,
            detectors=(_spec(MagicMock(return_value=detector_answer())),),
            settings_raw=INTRO_ONLY,
            force=True,
        )
        assert _run(forced, media, _pubs())[0] is None
        # Refreshed up to season audio, where it was handed to a worker.
        assert forced._refreshed == {media: {Source.CHAPTERS, Source.THEINTRODB, Source.INTRODB, Source.SKIPDB}}
        _run(forced, media, _pubs(), stage="process")
        assert forced._refreshed == {}

    def test_a_forced_file_done_on_the_checking_thread_leaves_nothing_behind(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        forced = _ctx(store, reg, settings_raw=INTRO_ONLY, force=True)
        out, probe = _run(forced, media, _pubs())
        assert out is not None and probe.call_count == 1
        assert forced._refreshed == {}


class TestRunMemo:
    def test_a_run_memo_is_kept_for_the_run_of_the_file_on_its_own_thread(self, store, media):
        ctx = _ctx(store, _registry(media, ServerType.PLEX))
        ctx.run_memo(media)["listing"] = 1
        assert ctx.run_memo(media) == {}  # outside a run nothing is kept
        with ctx._running(media):
            memo = ctx.run_memo(media)
            memo["listing"] = 2
            seen_elsewhere = []
            thread = threading.Thread(target=lambda: seen_elsewhere.append(dict(ctx.run_memo(media))))
            thread.start()
            thread.join()
            assert ctx.run_memo(media) is memo and seen_elsewhere == [{}]
        assert ctx.run_memo(media) == {}


class TestAnotherJobsRunOfTheFile:
    """A worker whose file another job's worker is running (the file run lock): how long it waits and how it gives the
    file back. The holder is a real worker run whose detector blocks until the test lets it go."""

    NEXT_RUN_ROW = "Another Intro & Credits job is running this file; trying again on the next job"
    RETRY_ROW = "Another Intro & Credits job is running this file; this job tries again in a few minutes"

    @pytest.fixture
    def scene(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        entered, release = threading.Event(), threading.Event()
        threads: list[threading.Thread] = []

        def blocking_detector(rec, **kwargs):
            entered.set()
            release.wait(20)
            return detector_answer(AUDIO_INTRO)

        def hold(*, frozen: bool = False, freeze_check=None) -> None:
            holder = _ctx(store, reg, detectors=(_spec(blocking_detector),), settings_raw=INTRO_ONLY)
            holder.freeze_check = freeze_check or (lambda: frozen)
            thread = threading.Thread(
                target=pipeline.process_item, args=(pipeline_helpers._item(media),), kwargs={"ctx": holder}, daemon=True
            )
            thread.start()
            threads.append(thread)
            assert entered.wait(5)

        def wait_for_it(waiter, **kwargs) -> tuple[list, threading.Thread]:
            out: list = []
            thread = threading.Thread(
                target=lambda: out.append(pipeline.process_item(pipeline_helpers._item(media), ctx=waiter, **kwargs)),
                daemon=True,
            )
            thread.start()
            threads.append(thread)
            return out, thread

        def waiting_now() -> bool:
            entry = pipeline_item.PATH_LOCKS._locks.get(media)
            return entry is not None and entry[1] >= 2  # the holder and the waiter

        with (
            patch.object(pipeline, "probe_media", return_value=pipeline_helpers._probe()),
            patched_publisher_for(side_effect=lambda server, cfg, **kw: ready_publisher()),
        ):
            yield SimpleNamespace(reg=reg, hold=hold, wait_for_it=wait_for_it, release=release, waiting_now=waiting_now)
            release.set()
            for thread in threads:
                thread.join(10)

    def _waiter(self, store, scene, *, retries: bool, cap: int = 500):
        waiter = _ctx(
            store,
            scene.reg,
            detectors=(_spec(MagicMock(return_value=detector_answer(AUDIO_INTRO))),),
            settings_raw=INTRO_ONLY,
        )
        waiter.busy_writes_retried = retries
        waiter.retry_file_cap = cap
        waiter.freeze_check = lambda: False
        return waiter

    def _given_back(self, out, wording):
        (outcome,) = out
        assert outcome.outcome_key == FileOutcome.WAITING.value
        (row,) = outcome.publisher_rows
        assert (row["server_id"], row["status"], row["reason_code"]) == (
            "plex-1",
            ServerStatus.WAITING.value,
            FILE_BUSY,
        )
        assert row["message"] == wording

    def test_a_frozen_holder_with_no_retry_gets_the_file_back_at_once_for_the_next_run(self, store, media, scene):
        scene.hold(frozen=True)  # frozen by its schedule's stop time: it holds the file until the next start
        waiter = self._waiter(store, scene, retries=False)
        out, thread = scene.wait_for_it(waiter)
        thread.join(3)
        assert not thread.is_alive()
        self._given_back(out, self.NEXT_RUN_ROW)
        assert waiter.busy_promised() == set()

    def test_a_running_holder_with_no_retry_is_waited_for_at_most_the_cap(self, store, media, scene, monkeypatch):
        monkeypatch.setattr(pipeline, "WORKER_FILE_WAIT_NO_RETRY_S", 0.6)
        scene.hold(frozen=False)
        waiter = self._waiter(store, scene, retries=False)
        started = time.monotonic()
        out, thread = scene.wait_for_it(waiter)
        thread.join(5)
        assert not thread.is_alive()
        assert time.monotonic() - started >= 0.6
        self._given_back(out, self.NEXT_RUN_ROW)

    def test_a_holder_whose_freeze_check_fails_is_waited_for_and_the_failure_logged_once(
        self, store, media, scene, monkeypatch, loguru_caplog
    ):
        # The waiter asks at every slice of its wait: one line says why it waits on, not one per slice.
        monkeypatch.setattr(pipeline, "WORKER_FILE_WAIT_NO_RETRY_S", 0.5)
        monkeypatch.setattr(pipeline_item, "_PATH_LOCK_SLICE_S", 0.05)
        broken_check = MagicMock(side_effect=RuntimeError("tracker gone"))
        scene.hold(freeze_check=broken_check)
        out, thread = scene.wait_for_it(self._waiter(store, scene, retries=False))
        thread.join(5)
        assert not thread.is_alive()
        self._given_back(out, self.NEXT_RUN_ROW)
        assert broken_check.call_count > 1
        said = [r for r in loguru_caplog.records if "Couldn't tell whether the job running" in r.getMessage()]
        assert [(r.levelname, r.getMessage().endswith(": RuntimeError('tracker gone')")) for r in said] == [
            ("DEBUG", True)
        ]

    def test_a_frozen_holder_with_a_retry_gets_the_file_back_at_once_with_the_retry(self, store, media, scene):
        scene.hold(frozen=True)
        waiter = self._waiter(store, scene, retries=True)
        out, thread = scene.wait_for_it(waiter)
        thread.join(3)
        assert not thread.is_alive()
        self._given_back(out, self.RETRY_ROW)
        assert waiter.busy_promised() == {media}

    def test_the_checking_stage_hands_the_file_on_without_taking_a_retry_promise(self, store, media, scene):
        # The check stage never waits and never gives a file back: a promise taken there would hold one of the job's
        # retry places for a file its worker may still run.
        scene.hold(frozen=True)
        waiter = self._waiter(store, scene, retries=True, cap=1)
        assert pipeline.check_item(pipeline_helpers._item(media), ctx=waiter) is None
        assert waiter.busy_promised() == set()
        assert waiter.may_promise_busy_retry("/media/other.mkv")

    def test_a_retry_promise_gone_by_the_give_back_keeps_the_worker_waiting(self, store, media, scene):
        # The promise is taken when the file is given back, not when the wait starts: the job's last retry place went
        # to another file meanwhile, so giving this one back would leave it with no retry at all.
        scene.hold(frozen=False)
        waiter = self._waiter(store, scene, retries=True, cap=1)
        paused = threading.Event()
        out, thread = scene.wait_for_it(waiter, pause_check=paused.is_set)
        wait_for(scene.waiting_now, timeout=5)
        assert waiter.promise_busy_retry("/media/other.mkv")  # the only place left
        paused.set()  # a paused job gives a file back at once when it can promise a retry
        thread.join(1.5)
        assert thread.is_alive(), "gave the file back with no retry to run it"
        scene.release.set()
        thread.join(10)
        (outcome,) = out
        # It ran the file once the holder let go (the holder had just sent the same markers).
        assert outcome.outcome_key == FileOutcome.UP_TO_DATE.value
        assert waiter.busy_promised() == {"/media/other.mkv"}

    def test_with_no_promise_left_the_wait_still_ends_at_the_cap(self, store, media, scene, monkeypatch):
        monkeypatch.setattr(pipeline, "WORKER_FILE_WAIT_NO_RETRY_S", 0.6)
        monkeypatch.setattr(pipeline, "WORKER_FILE_WAIT_S", 0.2)
        scene.hold(frozen=False)
        waiter = self._waiter(store, scene, retries=True, cap=1)
        assert waiter.promise_busy_retry("/media/other.mkv")
        out, thread = scene.wait_for_it(waiter, pause_check=lambda: True)
        thread.join(5)
        assert not thread.is_alive()
        self._given_back(out, self.NEXT_RUN_ROW)
        assert waiter.busy_promised() == {"/media/other.mkv"}


class TestSeasonAudioChecksAnIntroChapter:
    """An intro chapter an online answer ends inside waits for season audio in the same
    run; season audio and an online answer that agree overrule it, wherever they end the intro, and season audio that
    failed on the file or found nothing leaves the chapter deciding, without being asked again for it."""

    CHAPTERS = (
        Chapter(0, 126_771, "Chapter 1"),
        Chapter(126_771, 157_068, "Intro"),
        Chapter(157_068, None, "Chapter 2"),
    )
    INTRODB = Candidate(T.INTRO, 126_500, 145_000, Source.INTRODB)
    SETTINGS = intro_sources("chapters", "introdb", "skipdb", "season_audio")

    def _run_with_season_audio(self, store, media, detect, introdb=INTRODB, skipdb=None):
        spec = _spec(detect, needs_worker=lambda file, ctx: False, failed_here=season.season_audio_failed_here)
        reg = _registry(media, ServerType.PLEX)
        ctx = _ctx(
            store,
            reg,
            detectors=(spec,),
            settings_raw=self.SETTINGS,
            clients=_clients(
                introdb=LookupResult("ok", (introdb,)), skipdb=LookupResult("ok", (skipdb,) if skipdb else ())
            ),
        )
        out, _ = _run(ctx, media, _pubs(), probe=_probe(self.CHAPTERS))
        rec = store.get_file(media)
        return out, store.get_decisions(rec.id)[T.INTRO], next(iter(store.get_markers(rec.id).get(T.INTRO, ())), None)

    def test_a_detector_that_cant_run_keeps_its_place_in_the_users_order_and_isnt_waited_for(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        ctx = _ctx(
            store, reg, settings_raw=self.SETTINGS, clients=_clients(introdb=LookupResult("ok", (self.INTRODB,)))
        )  # no local detectors in this job
        with patch.object(intro_passes, "decide", wraps=decide.decide) as decided:
            _run(ctx, media, _pubs(), probe=_probe(self.CHAPTERS))
        dctx = decided.call_args.args[1]
        assert "season_audio" in dctx.source_order
        assert Source.SEASON_AUDIO in dctx.answered_sources
        rec = store.get_file(media)
        assert store.get_decisions(rec.id)[T.INTRO].status is DecisionStatus.DECIDED  # the chapter, not waiting

    def test_season_audio_agreeing_with_the_online_answer_overrules_the_chapter(self, store, media):
        detect = MagicMock(
            return_value=detector_answer(Candidate(T.INTRO, 126_900, 145_600, Source.SEASON_AUDIO, 1.0, "5/6"))
        )
        out, decision, marker = self._run_with_season_audio(store, media, detect)
        assert out.outcome_key == FileOutcome.PUBLISHED.value
        assert decision.status is DecisionStatus.DECIDED
        assert decision.reason.startswith(AUDIO_OVER_CHAPTER_REASON)
        # Season audio supplies the end (rule 13); the chapter's 157.068 s end, 11 s into the episode, is gone.
        assert marker.end_ms == 145_600
        assert set(marker.decided_by) == {"introdb", "season_audio"}
        detect.assert_called_once()

    @pytest.mark.parametrize(
        ("audio", "expected"),
        [
            ((126_900, 169_600), Marker(T.INTRO, 126_900, 170_200, ("introdb", "skipdb", "season_audio"))),
            ((126_900, 157_300), Marker(T.INTRO, 126_771, 157_068, ("chapters", "season_audio"))),
            (None, Marker(T.INTRO, 126_771, 157_068, ("chapters", "introdb", "skipdb"))),
        ],
        ids=["agrees-with-them", "agrees-with-the-chapter", "nothing"],
    )
    def test_season_audio_settles_a_chapter_two_online_answers_end_after(self, store, media, audio, expected):
        # Issue #629: IntroDB and SkipDB end the intro 13 s after the chapter does. Season audio is asked in the same
        # run and settles it; without its answer only the part the chapter and they share is published.
        found = [Candidate(T.INTRO, *audio, Source.SEASON_AUDIO, 1.0, "7/9")] if audio else []
        detect = MagicMock(return_value=detector_answer(*found))
        out, decision, marker = self._run_with_season_audio(
            store,
            media,
            detect,
            introdb=Candidate(T.INTRO, 126_500, 170_000, Source.INTRODB),
            skipdb=Candidate(T.INTRO, 126_500, 170_200, Source.SKIPDB),
        )
        detect.assert_called_once()
        assert marker == expected
        assert decision.status is DecisionStatus.DECIDED
        assert out.outcome_key == FileOutcome.PUBLISHED.value

    @pytest.mark.parametrize("published_before", [False, True], ids=["new-file", "recap-published-by-older-rules"])
    def test_the_same_chapters_recap_over_the_titles_goes(self, store, media, monkeypatch, published_before):
        # Severance S02E10: the "Recap" chapter covers the titles. The rules before left the intro undecided and
        # published that recap; keeping what they published must not put it back over the intro.
        chapters = (
            Chapter(0, 12_889, "Chapter 1"),
            Chapter(12_889, 111_363, "Recap"),
            Chapter(111_363, 122_363, "Chapter 2"),
            Chapter(122_363, 202_238, "Intro"),
            Chapter(202_238, None, "Chapter 3"),
        )
        detect = MagicMock(
            return_value=detector_answer(Candidate(T.INTRO, 10_526, 89_165, Source.SEASON_AUDIO, 1.0, "8/9"))
        )
        ctx = _ctx(
            store,
            _registry(media, ServerType.JELLYFIN),
            detectors=(_spec(detect, needs_worker=lambda file, ctx: False),),
            settings_raw={**self.SETTINGS, "detect": {"intro": True, "recap": True, "credits": False}},
            clients=_clients(
                introdb=LookupResult("ok", (Candidate(T.INTRO, 10_500, 90_438, Source.INTRODB),)),
                skipdb=LookupResult("ok", (Candidate(T.INTRO, 7_700, 87_500, Source.SKIPDB),)),
            ),
        )
        server = ready_publisher("jellyfin_bridge", ("intro", "credits", "recap"))
        pubs = {"jellyfin-1": server}
        if published_before:
            with monkeypatch.context() as older:
                older.setattr(decide_chapters, "_audio_over_chapter", lambda *args: None)
                _run(ctx, media, pubs, probe=_probe(chapters))
            before = store.get_markers(store.get_file(media).id)
            assert before == {T.RECAP: (Marker(T.RECAP, 12_889, 111_363, ("chapters",)),)}
            assert server.write.call_args.args[1] == list(before[T.RECAP])
            store.record_version_reruns([(media, DECIDE_RULES, DECIDE_RULES_VERSION - 1)])

        _run(ctx, media, pubs, probe=_probe(chapters))

        after = store.get_markers(store.get_file(media).id)
        assert after == {T.INTRO: (Marker(T.INTRO, 10_526, 87_500, ("introdb", "skipdb", "season_audio")),)}
        assert server.write.call_args.args[1] == list(after[T.INTRO])

    @pytest.mark.parametrize("answer", ["fails", "nothing"])
    def test_season_audio_that_cant_check_it_leaves_the_chapter_deciding(self, store, media, answer):
        calls = []

        def detect(file, *, ctx, **kwargs):
            calls.append(file.canonical_path)
            if answer == "fails":
                ctx.store.set_detector_failure(file.id, Source.SEASON_AUDIO, "fingerprint failed")
                raise DetectorUnavailableError("fingerprint failed")
            return detector_answer()

        out, decision, marker = self._run_with_season_audio(store, media, detect)
        assert decision.status is DecisionStatus.DECIDED
        assert marker == Marker(T.INTRO, 126_771, 157_068, ("chapters",))
        assert out.outcome_key == FileOutcome.PUBLISHED.value
        _again, _decision, marker = self._run_with_season_audio(store, media, detect)
        assert marker == Marker(T.INTRO, 126_771, 157_068, ("chapters",))
        assert calls == [media]  # not asked again for the chapter


class TestContradictionsAreSettledLast:
    """What disagreeing sources have in common gives an intro only where no other step of the decision does."""

    ORDER = ("chapters", "theintrodb", "introdb", "skipdb", "season_audio", "server_markers")
    A, B = (120_000, 180_000), (132_000, 195_000)
    LISTINGS = {Source.THEINTRODB: [A], Source.INTRODB: [B], Source.SKIPDB: [A, B]}
    CHAPTER = {Source.CHAPTERS: [(120_000, 150_000)], Source.INTRODB: [(120_000, 165_000)]}
    CHAPTER |= {Source.SKIPDB: [(120_000, 165_000)]}

    def _answered(self, store, media, answers, heard=None):
        ctx = _ctx(
            store,
            _registry(media, ServerType.PLEX),
            detectors=(_spec(MagicMock(return_value=detector_answer())),),
            settings_raw=intro_sources(*self.ORDER),
        )
        _run(ctx, media, _pubs(), stage="process")
        rec = store.get_file(media)
        for source, spans in answers.items():
            candidates = [c if isinstance(c, Candidate) else Candidate(T.INTRO, *c, source) for c in spans]
            copied = source is Source.SERVER_MARKERS_IMPORTED  # the database is read back from the row's detail
            detail = imported_detail("IntroDB Importer") if copied else ""
            store.replace_evidence(rec.id, source, candidates, detail=detail)
        if heard:
            store.replace_evidence(rec.id, Source.SEASON_AUDIO, [heard], version=1)
        return ctx, rec

    def _intro(self, store, media, answers, heard=None):
        ctx, rec = self._answered(store, media, answers, heard)
        decided = intro_passes.decide_from_stored(ctx, rec, frozenset({T.INTRO}))[T.INTRO]
        return [(m.start_ms, m.end_ms) for m in decided.markers], decided.reason

    @pytest.mark.parametrize(
        ("answers", "shared"),
        [(LISTINGS, (132_000, 180_000)), (CHAPTER, (120_000, 150_000))],
        ids=["listings", "chapter"],
    )
    def test_the_shared_part_counts_where_nothing_else_decides(self, store, media, answers, shared):
        intro, reason = self._intro(store, media, answers)
        assert intro == [shared] and SHARED_PART_REASON in reason

    @pytest.mark.parametrize(
        ("answers", "span"),
        [(LISTINGS, (240_000, 262_000)), (CHAPTER, (120_000, 165_000))],
        ids=["listings", "chapter"],
    )
    def test_titles_told_by_the_shows_name_come_first(self, store, media, answers, span):
        named = Candidate(T.INTRO, *span, Source.SEASON_AUDIO, 0.4, "2/5", shows_name=True)
        intro, reason = self._intro(store, media, answers, named)
        assert intro == [span] and SHARED_PART_REASON not in reason

    @pytest.mark.parametrize(
        ("answers", "titles", "opens_the_file"),
        [
            (LISTINGS, (240_000, 262_000), False),
            (LISTINGS, (0, 60_000), True),
            ({Source.SERVER_MARKERS: [(120_000, 150_000)]}, (240_000, 262_000), False),
        ],
        ids=["titles-after-a-scene", "titles-that-open-the-file", "nothing-listed-online"],
    )
    def test_no_step_decides_from_what_another_already_did(
        self, store, media, monkeypatch, answers, titles, opens_the_file
    ):
        named = Candidate(T.INTRO, *titles, Source.SEASON_AUDIO, 0.4, "2/5", shows_name=True)
        ctx, rec = self._answered(store, media, answers, named)
        decide_by, steps = intro_passes._decide_by, []

        def recording(ctx, rec, types, evidence, intro_chapter_limit, **how):
            steps.append((named in evidence, len(evidence), how.get("heard_to_ms"), how.get("settle_intro", False)))
            return decide_by(ctx, rec, types, evidence, intro_chapter_limit, **how)

        monkeypatch.setattr(intro_passes, "_decide_by", recording)
        intro_passes.decide_from_stored(ctx, rec, frozenset({T.INTRO}))
        assert len(steps) == len(set(steps)), steps
        without_the_titles = [heard_to for has_titles, _count, heard_to, _settle in steps if not has_titles]
        # Titles that open the file are weighed first against where the season hears a listed opening end, then without.
        assert without_the_titles == ([(), None] if opens_the_file else [None])

    @pytest.mark.parametrize("listed", ["a-copy-alone", "a-listing-and-its-copy"])
    def test_an_importers_copy_of_a_listing_is_left_out_like_the_listing(self, store, media, monkeypatch, listed):
        # Season audio's titles open the file with the show's name on screen; the listing lies elsewhere.
        named = Candidate(T.INTRO, 60_000, 100_000, Source.SEASON_AUDIO, 0.4, "2/5", shows_name=True)
        copy = Candidate(
            T.INTRO, 200_000, 240_000, Source.SERVER_MARKERS_IMPORTED, origin="jf-1", copied_from="introdb"
        )
        answers = {Source.SERVER_MARKERS_IMPORTED: [copy]}
        if listed == "a-listing-and-its-copy":
            answers[Source.INTRODB] = [(200_000, 240_000)]
        monkeypatch.setattr(intro_passes, "listed_titles", lambda *_args, **_kwargs: None)
        monkeypatch.setattr(intro_passes, "known_titles", lambda *_args: None)

        intro, reason = self._intro(store, media, answers, named)

        assert intro == [(60_000, 100_000)], reason

    @pytest.mark.parametrize(
        ("listings", "server", "expected"),
        [
            ({Source.SKIPDB: [(155_000, 231_700)]}, (152_000, 237_700), [(157_000, 237_800)]),
            ({Source.SKIPDB: [(155_000, 231_700)]}, (152_000, 260_000), []),  # the server has other titles
            (
                {Source.SKIPDB: [(155_000, 231_700)], Source.INTRODB: [(100_000, 180_000)]},
                (152_000, 237_700),
                [],
            ),  # two databases answer
        ],
        ids=["one-near-miss", "server-elsewhere", "two-databases"],
    )
    def test_one_listing_doesnt_count_against_titles_a_server_has_too(self, store, media, listings, server, expected):
        titles = Candidate(T.INTRO, 157_000, 237_800, Source.SEASON_AUDIO, 0.9, "9/10")
        ctx, rec = self._answered(store, media, {**listings, Source.SERVER_MARKERS: [server]}, titles)

        decided = intro_passes.decide_from_stored(ctx, rec, frozenset({T.INTRO}))[T.INTRO]

        assert [(m.start_ms, m.end_ms) for m in decided.markers] == expected, decided.reason

    def test_a_listing_and_its_copy_dont_contradict_the_shows_own_intros_together(self, store, media, monkeypatch):
        titles = Candidate(T.INTRO, 60_000, 100_000, Source.SEASON_AUDIO, 1.0, "2/2")
        copy = Candidate(
            T.INTRO, 200_000, 240_000, Source.SERVER_MARKERS_IMPORTED, origin="jf-1", copied_from="introdb"
        )
        monkeypatch.setattr(intro_passes, "listed_titles", lambda *_args, **_kwargs: None)
        monkeypatch.setattr(intro_passes, "known_titles", lambda *_args: titles)
        answers = {Source.INTRODB: [(200_000, 240_000)], Source.SERVER_MARKERS_IMPORTED: [copy]}

        intro, reason = self._intro(store, media, answers)

        assert intro == [(60_000, 100_000)], reason

    @pytest.mark.parametrize("told_by", ["listed_titles", "known_titles"])
    def test_titles_the_shows_other_episodes_tell_come_first(self, store, media, monkeypatch, told_by):
        titles = Candidate(T.INTRO, 120_000, 165_000, Source.SEASON_AUDIO, 1.0, "2/2")
        for tell in ("listed_titles", "known_titles"):
            monkeypatch.setattr(intro_passes, tell, lambda *_args, _found=titles if tell == told_by else None: _found)
        intro, reason = self._intro(store, media, self.CHAPTER)
        assert intro == [(120_000, 165_000)] and SHARED_PART_REASON not in reason

    @pytest.mark.parametrize("told_by", ["listed_titles", "known_titles"])
    @pytest.mark.parametrize(
        ("server", "span"),
        [((317_000, 359_000), (320_000, 361_000)), ((200_000, 240_000), (0, 18_600))],
        ids=["server-has-them-too", "server-elsewhere"],
    )
    def test_titles_the_season_and_a_server_have_come_before_a_listed_prologue(
        self, store, media, monkeypatch, told_by, server, span
    ):
        """Battlestar Galactica S03E11: SkipDB lists the prologue every episode opens on; the titles come after a
        scene."""
        prologue = Candidate(T.INTRO, 0, 18_600, Source.SEASON_AUDIO, 1.0, "2/2", shows_name=True)
        for tell in ("listed_titles", "known_titles"):
            monkeypatch.setattr(intro_passes, tell, lambda *_args, _found=prologue if tell == told_by else None: _found)
        answers = {Source.SKIPDB: [(0, 18_600)], Source.SERVER_MARKERS: [server]}
        titles = Candidate(T.INTRO, 320_000, 361_000, Source.SEASON_AUDIO, 0.9, "17/19")
        intro, reason = self._intro(store, media, answers, titles)
        assert intro == [span], reason

    @pytest.mark.parametrize(
        ("heard", "stale"),
        [((0, 15_000), False), ((200_000, 240_000), True)],
        ids=["a-logo", "a-marker-of-an-earlier-file"],
    )
    def test_what_does_not_count_as_titles_a_server_has_too_blocks_nothing(
        self, store, media, monkeypatch, heard, stale
    ):
        titles = Candidate(T.INTRO, 320_000, 361_000, Source.SEASON_AUDIO, 1.0, "2/2", shows_name=True)
        monkeypatch.setattr(intro_passes, "known_titles", lambda *_args: titles)
        monkeypatch.setattr(intro_passes, "listed_titles", lambda *_args, **_kwargs: None)
        marker = Candidate(T.INTRO, *heard, Source.SERVER_MARKERS, stale=stale)
        answers = {Source.SKIPDB: [(320_000, 361_000)], Source.SERVER_MARKERS: [marker]}
        intro, reason = self._intro(
            store, media, answers, Candidate(T.INTRO, *heard, Source.SEASON_AUDIO, 0.9, "17/19", shows_name=False)
        )
        assert intro == [(320_000, 361_000)], reason

    @pytest.mark.parametrize("told_by", ["listed_titles", "known_titles"])
    def test_titles_other_episodes_tell_wait_for_this_files_season_audio_answer(
        self, store, media, monkeypatch, told_by
    ):
        titles = Candidate(T.INTRO, 120_000, 165_000, Source.SEASON_AUDIO, 1.0, "2/2")
        for tell in ("listed_titles", "known_titles"):
            monkeypatch.setattr(
                intro_passes, tell, lambda *_args, _found=titles if tell == told_by else None, **_kw: _found
            )
        ctx, rec = self._answered(store, media, self.CHAPTER)
        store.replace_evidence(rec.id, Source.SEASON_AUDIO, [])  # no version: not answered for this file yet
        decided = intro_passes.decide_from_stored(ctx, rec, frozenset({T.INTRO}))[T.INTRO]
        assert [(m.start_ms, m.end_ms) for m in decided.markers] == [(120_000, 150_000)]
        assert SHARED_PART_REASON in decided.reason

    def test_a_listed_opening_the_season_plays_does_not_settle_one(self, store, media, monkeypatch):
        """Alien: Earth S01E03: the listing holds the channel's logos and the start of the titles in the chapter."""
        opening = Candidate(T.INTRO, 0, 20_310, Source.SEASON_AUDIO, 1.0, "3/3", shows_name=True)
        monkeypatch.setattr(intro_passes, "listed_opening_heard", lambda *_args: opening)
        answers = {
            Source.CHAPTERS: [(16_000, 54_000)],
            Source.INTRODB: [(0, 21_000)],
            Source.SERVER_MARKERS: [(1_000, 22_000)],
            Source.THEINTRODB: [(16_000, 54_000)],
            Source.SKIPDB: [(32_000, 52_000)],
        }
        intro, reason = self._intro(store, media, answers)
        assert intro == [] and "season_audio" not in reason


@pytest.mark.parametrize("node_wording", ["trying again on the next job", "trying again on the next run"])
def test_a_busy_message_from_an_older_node_is_reworded_when_this_job_retries_the_file(node_wording):
    """Plex database nodes 1.2.1 and older still say "next run"; the row must promise the retry this job queues."""
    from media_preview_generator.markers.pipeline_publish import _busy_wording
    from media_preview_generator.plex_db.errors import RETRY_SOON

    ctx = SimpleNamespace(promise_busy_retry=lambda _path: True, busy_holds_left=lambda _path: True)
    message = f"Plex's database is busy; {node_wording}"
    assert _busy_wording(ctx, message, "/m/a.mkv") == f"Plex's database is busy; {RETRY_SOON}"


def test_a_node_name_that_cant_be_read_is_left_out_of_the_line_and_the_reason_logged(loguru_caplog):
    with patch("media_preview_generator.nodes.executor.placement_label", side_effect=RuntimeError("no placement")):
        assert pipeline_log.node_label("NVIDIA", "cuda:0") == ""
    (record,) = [r for r in loguru_caplog.records if r.getMessage().startswith("Couldn't name the node")]
    assert (record.levelname, record.getMessage()) == (
        "DEBUG",
        "Couldn't name the node for a job log line: RuntimeError('no placement')",
    )
