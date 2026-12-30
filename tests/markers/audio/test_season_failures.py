"""Season members that can't be read, failed steps and files changing while the season runs."""

from __future__ import annotations

import os
import sqlite3
import subprocess
import threading
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.marker_types import Candidate, FileIdentity, Marker, MarkerType, Source
from media_preview_generator.markers import (
    intro_passes,
    pipeline,
    pipeline_context,
    pipeline_setup,
)
from media_preview_generator.markers.audio import (
    POINT_S,
    fingerprint,
    matcher,
    season,
    season_clock,
    season_members,
)
from media_preview_generator.markers.credits.textdet_helper import TextDetState
from media_preview_generator.markers.decide_chapters import AUDIO_OVER_CHAPTER_REASON
from media_preview_generator.markers.decide_model import DecisionStatus
from media_preview_generator.markers.outcomes import FileOutcome
from media_preview_generator.markers.settings import load_global, validate_global
from media_preview_generator.markers.sources.chapters import CHAPTER_RULES_VERSION, chapter_candidates
from media_preview_generator.markers.store import MarkerStore
from media_preview_generator.media.ffprobe import Chapter, MediaProbe, ProbeError, ProbeStalledError
from media_preview_generator.servers.base import ServerType
from tests.helpers.waiting import wait_for
from tests.markers.audio.helpers import (
    DUR,
    IDB_ALONE,
    SEASON_RAW,
    Audio,
    fake_points,
    noise,
    planted_ms,
    season_spec,
)
from tests.markers.audio.season_helpers import (
    _cache_previous_season,
    _chapter_probe,
    _detect_and_store,
    _episode_noise,
    _evidence,
    _intro_decision,
    _introdb_answer,
    _write,
    season_context,
)
from tests.markers.audio.store_helpers import on_disk_identity, record
from tests.markers.fakes import ready_publisher
from tests.markers.pipeline_helpers import _ctx, _item, _registry, _run, patched_publisher_for
from tests.markers.store_seeds import count_rows


class TestFailures:
    def test_the_episodes_own_fingerprint_failing_stores_nothing(self, store, show):
        e1, _, _ = show(1, 3)
        ctx = season_context(store, e1)
        with Audio(fail={e1}):
            out, _ = _run(ctx, e1, {"plex-1": ready_publisher()}, stage="process")
        rec = store.get_file(e1)
        # A read of the file itself that failed is the file's result, not "no markers" (it is read again next run).
        assert out.outcome_key == FileOutcome.FAILED.value
        assert out.message.startswith("Couldn't read the intro's audio: ffmpeg exited 1; ")
        assert [r["status"] for r in out.publisher_rows] == ["failed"]
        assert store.evidence_version(rec.id, Source.SEASON_AUDIO) is None
        assert store.get_detector_run(rec.id, Source.SEASON_AUDIO) is None

    def test_a_sibling_that_fails_is_left_out_and_makes_the_answer_due_again(self, store, show):
        e1, e2, e3 = show(1, 3)
        ctx = season_context(store, e1)
        with Audio(fail={e3}):
            _run(ctx, e1, {"plex-1": ready_publisher()}, stage="process")
        (cand,) = _evidence(store, e1, Source.SEASON_AUDIO)
        assert cand.origin == "1/1"
        assert season.season_audio_due(store.get_file(e1), ctx) is False
        # e3 has no fingerprint, but ffmpeg failed on it just now: other episodes' steps leave it out for a day.
        assert season.season_audio_needs_worker(store.get_file(e1), ctx) is False
        with Audio():
            _run(ctx, e3, {"plex-1": ready_publisher()}, stage="process")  # e3's own run fingerprints it
        assert season.season_audio_due(store.get_file(e1), ctx) is True

    def test_a_sibling_changed_on_disk_is_not_read_or_rewritten(self, store, show):
        e1, e2, _ = show(1, 3)
        old = store.upsert_file(FileIdentity(e2, 1, 1), duration_ms=DUR, season_key=os.path.dirname(e2), is_movie=False)
        with Audio() as audio:
            _run(season_context(store, e1), e1, {"plex-1": ready_publisher()}, stage="process")
        assert e2 not in audio.computed
        assert store.get_file(e2) == old

    def test_siblings_ffprobe_cant_read_are_left_out(self, store, show):
        e1, e2, e3 = show(1, 3)
        answers = {e2: MediaProbe(None, ()), e3: ProbeError("ffprobe exited 1")}

        def probe(path, *, ffprobe, timeout_s=60.0):
            if isinstance(answers.get(path), Exception):
                raise answers[path]
            return answers.get(path, MediaProbe(DUR, ()))

        with Audio() as audio, patch.object(season_members, "probe_media", side_effect=probe):
            _run(season_context(store, e1), e1, {"plex-1": ready_publisher()}, stage="process")
        assert audio.computed == [e1] and store.get_file(e2) is None and store.get_file(e3) is None
        assert _evidence(store, e1, Source.SEASON_AUDIO) == [] == _evidence(store, e1, Source.SEASON_AUDIO_PREVIOUS)

    def test_a_sibling_that_cant_be_fingerprinted_is_not_fingerprinted_again_by_every_episode(self, store, show):
        paths = show(1, 10)
        broken = paths[4]
        registry = _registry(paths[0], ServerType.PLEX)
        clock = {"now": datetime(2026, 9, 13, tzinfo=UTC)}

        def run(ctx, path):
            if _run(ctx, path, {"plex-1": ready_publisher()})[0] is None:
                _run(ctx, path, {"plex-1": ready_publisher()}, stage="process")

        def job(items):
            """A job over ``items``; returns how many times ffmpeg ran on the broken file."""
            audio.computed.clear()
            ctx = _ctx(store, registry, settings_raw=SEASON_RAW, detectors=(season_spec(),), now=lambda: clock["now"])
            for path in items:
                run(ctx, path)
            return audio.computed.count(broken)

        with Audio(fail={broken}, points=_episode_noise) as audio:
            # The first episode's step, then the broken file's own run (which always tries); was once per episode.
            assert job(paths) == 2
            assert job([paths[0]]) == 0
            (e11,) = show(1, 11)[10:]
            assert job([e11]) == 0  # a new episode, within the day
            clock["now"] += timedelta(days=1)
            (e12,) = show(1, 12)[11:]
            assert job([e12]) == 1  # a day later, one step tries it again

    @pytest.mark.parametrize(
        ("target", "failed_ago", "same_identity", "force", "tried"),
        [
            ("sibling", timedelta(hours=23), True, False, False),
            ("sibling", timedelta(days=1), True, False, True),
            ("sibling", timedelta(hours=23), False, False, True),
            ("sibling", timedelta(hours=23), True, True, True),
            ("own", timedelta(hours=23), True, False, True),
        ],
        ids=["sibling-within-a-day", "sibling-a-day-later", "sibling-changed-since", "sibling-forced", "own-run"],
    )
    def test_a_fingerprint_failure_is_skipped_only_by_other_episodes_for_a_day_while_the_file_is_unchanged(
        self, store, show, target, failed_ago, same_identity, force, tried
    ):
        e1, e2, e3 = show(1, 3)
        now = datetime(2026, 9, 13, tzinfo=UTC)
        failed_as = FileIdentity(e2, *(on_disk_identity(e2) if same_identity else (1, 1)))
        store.record_member_fingerprint_failure(failed_as, now - failed_ago, forget_before=now - timedelta(days=30))
        ctx = _ctx(
            store,
            _registry(e1, ServerType.PLEX),
            settings_raw=SEASON_RAW,
            detectors=(season_spec(),),
            force=force,
            now=lambda: now,
        )
        with Audio() as audio:
            _run(ctx, e1 if target == "sibling" else e2, {"plex-1": ready_publisher()}, stage="process")
        assert (e2 in audio.computed) is tried
        assert e3 in audio.computed

    def test_a_files_own_failed_run_keeps_a_later_siblings_step_from_fingerprinting_it(self, store, show):
        e1, e2 = show(1, 2)
        with Audio(fail={e1}) as audio:
            _run(season_context(store, e1), e1, {"plex-1": ready_publisher()}, stage="process")
            assert store.member_fingerprint_failed_at(FileIdentity(e1, *on_disk_identity(e1))) is not None
            audio.computed.clear()
            _run(season_context(store, e2), e2, {"plex-1": ready_publisher()}, stage="process")
        assert audio.computed == [e2]

    def test_siblings_waiting_on_a_file_that_fails_meanwhile_dont_run_ffmpeg_on_it_again(self, store, show):
        paths = show(1, 5)
        broken, siblings = paths[4], paths[:4]
        for path in paths:
            record(store, path)
        waiting, guard, all_waiting = [], threading.Lock(), threading.Event()
        real_ensure = fingerprint.ensure_fingerprint

        def ensure(store_, rec_, **kwargs):
            if rec_.canonical_path == broken and kwargs.get("wait", True):
                with guard:
                    waiting.append(rec_.canonical_path)
                    if len(waiting) == len(siblings) - 1:  # all but the one running ffmpeg on it
                        all_waiting.set()
            return real_ensure(store_, rec_, **kwargs)

        def compute(path, duration_ms, *, ffmpeg, cancel_check=None, retime=None, **_worker):
            audio.computed.append(path)
            if path == broken:
                all_waiting.wait(10)  # every sibling's step is at the broken file before ffmpeg fails on it
                raise fingerprint.FingerprintError("ffmpeg exited 1")
            return _episode_noise(path)

        errors = []
        real_record = season_members.record_fingerprint_failure

        def slow_record(ctx, rec, *args):  # a slow store write between ffmpeg failing and the failure being recorded
            time.sleep(0.05)
            real_record(ctx, rec, *args)

        def detect(path):
            try:
                season.detect_season_audio(store.get_file(path), ctx=season_context(store, path))
            except Exception as exc:  # pragma: no cover - reported below
                errors.append(exc)

        with (
            Audio() as audio,
            patch.object(fingerprint, "compute_fingerprint", side_effect=compute),
            patch.object(season, "ensure_fingerprint", side_effect=ensure),
            patch.object(season, "record_fingerprint_failure", side_effect=slow_record),
        ):
            threads = [threading.Thread(target=detect, args=(path,)) for path in siblings]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(20)
        assert errors == [] and all_waiting.is_set()
        assert audio.computed.count(broken) == 1

    def test_a_sibling_whose_fingerprint_is_cancelled_is_not_remembered_as_a_failure(self, store, show):
        e1, e2, e3 = show(1, 3)
        rec = record(store, e1)
        cancelled = threading.Event()

        def compute(path, duration_ms, *, ffmpeg, cancel_check=None, retime=None, **_worker):
            if path == e2:
                cancelled.set()  # the user cancels while ffmpeg reads E2
                raise fingerprint.FingerprintError("Fingerprinting cancelled")
            return fake_points(path)

        with (
            Audio(),
            patch.object(fingerprint, "compute_fingerprint", side_effect=compute),
            pytest.raises(pipeline_context.DetectorUnavailableError),
        ):
            season.detect_season_audio(rec, ctx=season_context(store, e1), cancel_check=cancelled.is_set)
        assert store.member_fingerprint_failed_at(FileIdentity(e2, *on_disk_identity(e2))) is None

    def test_stalled_fingerprint_ffmpegs_stop_the_season_at_that_sibling_and_blame_no_file(self, store, show):
        e1, e2, e3 = show(1, 3)
        rec = record(store, e1)

        def compute(path, duration_ms, *, ffmpeg, cancel_check=None, retime=None, **_worker):
            audio.computed.append(path)
            if path == e2:
                raise fingerprint.FingerprintStalledError("2 earlier fingerprint ffmpegs are still stuck")
            return fake_points(path)

        with (
            Audio() as audio,
            patch.object(fingerprint, "compute_fingerprint", side_effect=compute),
            pytest.raises(pipeline_context.DetectorUnavailableError, match="still stuck"),
        ):
            season.detect_season_audio(rec, ctx=season_context(store, e1))
        assert audio.computed == [e1, e2]  # E3 would meet the same stalled mount: not tried
        assert store.member_fingerprint_failed_at(FileIdentity(e2, *on_disk_identity(e2))) is None
        assert store.get_detector_failure(rec.id, Source.SEASON_AUDIO) is None

    def test_stalled_ffprobes_stop_the_season_at_that_sibling_and_blame_no_file(self, store, show):
        e1, e2, e3 = show(1, 3)
        rec = record(store, e1)
        probed: list[str] = []

        def probe(path, **kwargs):
            probed.append(path)
            if path == e2:
                raise ProbeStalledError(f"Not reading {path}: 2 earlier ffprobes are still stuck")
            return MediaProbe(DUR, ())

        with (
            Audio(),
            patch.object(season_members, "probe_media", side_effect=probe),
            pytest.raises(pipeline_context.DetectorUnavailableError, match="still stuck"),
        ):
            season.detect_season_audio(rec, ctx=season_context(store, e1))
        # Its own frame rate first (a record from before frame rates were read), then E2; E3 would meet the same stall.
        assert probed == [e1, e2]
        assert store.member_probe_failed_at(FileIdentity(e2, *on_disk_identity(e2))) is None
        assert store.get_detector_failure(rec.id, Source.SEASON_AUDIO) is None

    def test_a_member_ffprobe_cant_start_for_counts_as_unread_for_the_chapter_check(self, store, show):
        e1, e2, e3 = show(1, 3)

        def probe(path, **kwargs):
            if path == e2:
                raise ProbeStalledError(f"Not reading {path}: 2 earlier ffprobes are still stuck")
            return MediaProbe(DUR, (Chapter(0, 30_000, "Intro"), Chapter(30_000, None, "C1")))

        with patch.object(season_members, "probe_media", side_effect=probe):
            limit = season_members.season_intro_chapter_limit(season_context(store, e1), e1)
        assert limit is None  # one other episode's length is not enough
        assert store.member_probe_failed_at(FileIdentity(e2, *on_disk_identity(e2))) is None  # read again next time
        assert store.get_file(e3) is not None and store.get_file(e2) is None

    def test_stalled_fingerprint_ffmpegs_are_not_this_episodes_failure(self, store, show):
        e1, _ = show(1, 2)
        rec = record(store, e1)
        stalled = fingerprint.FingerprintStalledError("2 earlier fingerprint ffmpegs are still stuck")
        with (
            Audio(),
            patch.object(fingerprint, "compute_fingerprint", side_effect=stalled),
            pytest.raises(pipeline_context.DetectorUnavailableError, match="still stuck"),
        ):
            season.detect_season_audio(rec, ctx=season_context(store, e1))
        assert store.get_detector_failure(rec.id, Source.SEASON_AUDIO) is None
        assert store.member_fingerprint_failed_at(FileIdentity(e1, *on_disk_identity(e1))) is None

    @pytest.mark.parametrize("own", [True, False], ids=["own-file", "sibling"])
    def test_a_file_another_frozen_job_holds_is_nobodys_failure(self, store, show, own):
        # A job frozen by its schedule's stop time holds a file's fingerprint: this episode's step waits no longer than
        # a fingerprint takes. Its own file held gives no answer this time; a sibling held is left out, and the season
        # step goes on. Nothing is recorded against either file.
        e1, e2, e3 = show(1, 3)
        rec = record(store, e1)
        held = e1 if own else e2
        busy = fingerprint.FingerprintBusyError("Not fingerprinting it: another job has held it")
        real_ensure = fingerprint.ensure_fingerprint

        def ensure(store_, member, **kwargs):
            if member.canonical_path == held:
                raise busy
            return real_ensure(store_, member, **kwargs)

        with Audio() as audio, patch.object(season, "ensure_fingerprint", side_effect=ensure):
            if own:
                with pytest.raises(pipeline_context.DetectorUnavailableError, match="another job"):
                    season.detect_season_audio(rec, ctx=season_context(store, e1))
            else:
                season.detect_season_audio(rec, ctx=season_context(store, e1))
        assert held not in audio.computed
        assert audio.computed == ([] if own else [e1, e3])  # the step went on past the held sibling
        assert store.get_detector_failure(rec.id, Source.SEASON_AUDIO) is None
        assert store.member_fingerprint_failed_at(FileIdentity(held, *on_disk_identity(held))) is None

    def test_a_file_whose_own_fingerprint_failed_lately_still_needs_a_worker(self, store, show):
        e1, e2 = show(1, 2)
        with Audio(fail={e1}):
            _run(season_context(store, e2), e2, {"plex-1": ready_publisher()}, stage="process")  # e2's step fails on e1
        rec = store.get_file(e1)
        assert store.member_fingerprint_failed_at(FileIdentity(e1, rec.size, rec.mtime_ns)) is not None
        ctx = season_context(store, e1)
        assert season.season_audio_needs_worker(rec, ctx) is True
        assert season.season_audio_needs_worker(store.get_file(e2), ctx) is False

    def test_a_cancelled_fingerprint_is_not_remembered_as_a_failure(self, store, show):
        e1, _ = show(1, 2)
        rec = record(store, e1)
        cancelled = fingerprint.FingerprintError("Fingerprinting cancelled")
        with (
            Audio(),
            patch.object(season, "ensure_fingerprint", side_effect=cancelled),
            pytest.raises(pipeline_context.DetectorUnavailableError),
        ):
            season.detect_season_audio(rec, ctx=season_context(store, e1), cancel_check=lambda: True)
        assert store.get_detector_failure(rec.id, Source.SEASON_AUDIO) is None

    def test_chromaprint_gone_at_run_time_stores_nothing(self, store, show):
        e1, _ = show(1, 2)
        ctx = season_context(store, e1)
        with Audio() as audio, patch.object(season, "chromaprint_ffmpeg", return_value=None):
            _run(ctx, e1, {"plex-1": ready_publisher()}, stage="process")
        rec = store.get_file(e1)
        assert audio.computed == [] and store.evidence_version(rec.id, Source.SEASON_AUDIO) is None

    def test_a_pause_holds_the_step_before_the_next_sibling_until_the_resume(self, store, show):
        e1, _e2, _e3 = show(1, 3)
        ctx = season_context(store, e1)
        rec = record(store, e1)
        paused = threading.Event()
        seen_paused: list[bool] = []
        with Audio() as audio:
            real = audio.compute

            def compute(path, *args, **kwargs):
                seen_paused.append(paused.is_set())
                if path == e1:  # everything is paused while this episode's own fingerprint runs
                    paused.set()
                    threading.Timer(0.4, paused.clear).start()
                return real(path, *args, **kwargs)

            with patch.object(fingerprint, "compute_fingerprint", side_effect=compute):
                started = time.monotonic()
                season.detect_season_audio(rec, ctx=ctx, pause_check=paused.is_set)
        assert audio.computed[0] == e1 and len(audio.computed) == 3
        assert seen_paused == [False, False, False]  # no sibling was started while paused
        assert time.monotonic() - started >= 0.35

    def test_a_cancel_while_paused_between_siblings_stops_the_step(self, store, show):
        e1, _e2, _e3 = show(1, 3)
        ctx = season_context(store, e1)
        rec = record(store, e1)
        cancelled = threading.Event()
        with Audio() as audio, pytest.raises(pipeline_context.DetectorUnavailableError, match="cancelled"):
            threading.Timer(0.2, cancelled.set).start()
            season.detect_season_audio(rec, ctx=ctx, pause_check=lambda: True, cancel_check=cancelled.is_set)
        assert audio.computed == [e1]

    def test_cancelling_stops_before_the_next_sibling(self, store, show):
        e1, _, _ = show(1, 3)
        ctx = season_context(store, e1)
        rec = record(store, e1)
        with Audio() as audio, pytest.raises(pipeline_context.DetectorUnavailableError):
            season.detect_season_audio(rec, ctx=ctx, cancel_check=lambda: True)
        assert audio.computed == [e1]
        assert store.get_detector_run(rec.id, Source.SEASON_AUDIO) is None

    def test_a_failure_while_the_answer_is_stored_leaves_it_due(self, store, show):
        e1, _ = show(1, 2)
        real_write = MarkerStore._write_evidence

        def failing(conn, file_id, source, *args):
            if source is Source.SEASON_AUDIO:
                raise sqlite3.OperationalError("disk I/O error")  # or the process ends here
            return real_write(conn, file_id, source, *args)

        with Audio():
            _run(season_context(store, e1), e1, {"plex-1": ready_publisher()}, stage="process")
            (before,) = _evidence(store, e1, Source.SEASON_AUDIO)
            show(1, 3)
            with (
                patch.object(MarkerStore, "_write_evidence", staticmethod(failing)),
                pytest.raises(sqlite3.OperationalError),
            ):
                _run(season_context(store, e1), e1, {"plex-1": ready_publisher()}, stage="process")
            ctx = season_context(store, e1)
            assert season.season_audio_due(store.get_file(e1), ctx) is True
            _run(ctx, e1, {"plex-1": ready_publisher()}, stage="process")
            (after,) = _evidence(store, e1, Source.SEASON_AUDIO)
        assert (before.origin, after.origin) == ("1/1", "2/2")

    @staticmethod
    def _decided_with_season_audio(store, show):
        """E1 decided by IntroDB and a 1/1 season audio match; E3-E6 then arrive with another opening."""
        e1, e2 = show(1, 2)
        intro = noise(11, 240)

        def points(path):
            body = _episode_noise(path)
            if os.path.basename(path).endswith(("E01.mkv", "E02.mkv")):
                body[200:440] = intro
            return body

        clients = _introdb_answer(round(200 * POINT_S * 1000), round(439 * POINT_S * 1000))
        ctx = _ctx(
            store, _registry(e1, ServerType.PLEX), settings_raw=SEASON_RAW, detectors=(season_spec(),), clients=clients
        )
        with Audio(points=points):
            for path in (e1, e2):
                _run(ctx, path, {"plex-1": ready_publisher()}, stage="process")
        show(1, 6)  # against E3-E6 its answer would fall below quorum, but it can't be matched again
        return e1, clients

    @staticmethod
    def _decided_with_the_previous_season_hint(store, show):
        """A new season's first episode decided by IntroDB and the previous season's hint; its season then arrives."""
        _cache_previous_season(store, show(1, 4))
        (s2e1,) = show(2, 1)
        start, end = planted_ms(s2e1)
        clients = _introdb_answer(start, end - 1_000)
        ctx = _ctx(
            store,
            _registry(s2e1, ServerType.PLEX),
            settings_raw=SEASON_RAW,
            detectors=(season_spec(),),
            clients=clients,
        )
        with Audio():
            _run(ctx, s2e1, {"plex-1": ready_publisher()}, stage="process")
        show(2, 3)
        return s2e1, clients

    @pytest.mark.parametrize(
        ("decided", "answer"),
        [
            ("_decided_with_season_audio", Source.SEASON_AUDIO),
            ("_decided_with_the_previous_season_hint", Source.SEASON_AUDIO_PREVIOUS),
        ],
        ids=["season-audio", "previous-season-hint"],
    )
    def test_without_chromaprint_a_stored_season_audio_answer_no_longer_decides(self, store, show, decided, answer):
        target, clients = getattr(self, decided)(store, show)
        registry = _registry(target, ServerType.PLEX)
        assert store.get_markers(store.get_file(target).id)[MarkerType.INTRO][0].decided_by == ("introdb", answer.value)
        with patch.object(season, "chromaprint_ffmpeg", return_value=None):
            detectors = pipeline_setup.default_local_detectors(
                _ctx(store, registry, settings_raw=SEASON_RAW).settings, MagicMock()
            )
        assert detectors == ()
        ctx = _ctx(store, registry, settings_raw=SEASON_RAW, detectors=detectors, clients=clients)
        ctx.chromaprint = fingerprint.ChromaprintState.ABSENT  # what build_context records for this container
        with Audio():
            out, _ = _run(ctx, target, {"plex-1": ready_publisher()})
        # The write took our intro off Plex, so the file counts as written; the undecided intro's reason is in its
        # message.
        assert out.outcome_key == FileOutcome.PUBLISHED.value
        assert f"intro: none ({IDB_ALONE})" in out.message
        assert _intro_decision(store, target) == (DecisionStatus.NO_EVIDENCE, IDB_ALONE, None)
        assert _evidence(store, target, answer)  # kept for when chromaprint is back

    def test_a_chromaprint_check_that_didnt_answer_keeps_stored_season_audio_answers_deciding(
        self, store, show, tmp_path
    ):
        target, clients = self._decided_with_season_audio(store, show)
        registry = _registry(target, ServerType.PLEX)
        ffmpeg = tmp_path / "ffmpeg"
        ffmpeg.write_text("")
        ffmpeg.chmod(0o755)
        settings = _ctx(store, registry, settings_raw=SEASON_RAW).settings
        fingerprint.forget_chromaprint_answers()
        try:
            with (
                patch.object(fingerprint, "JELLYFIN_FFMPEG_PATH", str(tmp_path / "missing")),
                patch.object(fingerprint.shutil, "which", return_value=None),
                patch.object(fingerprint.subprocess, "run", side_effect=subprocess.TimeoutExpired("ffmpeg", 20)),
            ):
                state = fingerprint.chromaprint_state(str(ffmpeg))
                detectors = pipeline_setup.default_local_detectors(
                    settings, SimpleNamespace(ffmpeg_path=str(ffmpeg)), state
                )
        finally:
            fingerprint.forget_chromaprint_answers()
        assert (state, detectors) == (fingerprint.ChromaprintState.UNKNOWN, ())
        ctx = _ctx(store, registry, settings_raw=SEASON_RAW, detectors=detectors, clients=clients)
        ctx.chromaprint = state
        with Audio():
            _run(ctx, target, {"plex-1": ready_publisher()})
        rec = store.get_file(target)
        assert store.get_decisions(rec.id)[MarkerType.INTRO].status is DecisionStatus.DECIDED
        assert store.get_markers(rec.id)[MarkerType.INTRO][0].decided_by == ("introdb", "season_audio")

    @pytest.mark.parametrize(
        ("detectors", "chromaprint"),
        [("registered", "available"), ("none", "absent"), ("none", "unknown")],
        ids=["registered", "absent", "unknown"],
    )
    def test_a_chapter_a_stored_season_audio_answer_overrules_never_decides(self, store, show, detectors, chromaprint):
        (path,) = show(1, 1)
        rec = record(store, path)
        store.set_frame_rate(rec.id, None, identity=(rec.size, rec.mtime_ns))  # probed as this build probes a file
        intro_chapter = chapter_candidates(_chapter_probe(60_000, at_ms=0))  # an "Intro" chapter at 0-60 s
        store.replace_evidence(rec.id, Source.CHAPTERS, intro_chapter, version=CHAPTER_RULES_VERSION)
        store.replace_evidence(rec.id, Source.INTRODB, [Candidate(MarkerType.INTRO, 300_000, 390_000, Source.INTRODB)])
        audio = Candidate(MarkerType.INTRO, 300_000, 390_000, Source.SEASON_AUDIO, 1.0, "2/2")
        store.replace_evidence(rec.id, Source.SEASON_AUDIO, [audio])
        ctx = _ctx(
            store,
            _registry(path, ServerType.PLEX),
            settings_raw=SEASON_RAW,
            detectors=(season_spec(),) if detectors == "registered" else (),
        )
        ctx.chromaprint = fingerprint.ChromaprintState(chromaprint)

        decision = intro_passes.decide_from_stored(ctx, rec, frozenset({MarkerType.INTRO}))[MarkerType.INTRO]

        # IntroDB and season audio agree against the chapter. Where season audio can't run any more its stored answer
        # doesn't decide, and the chapter alone, which would without it, stays unpublished.
        assert decision.reason == AUDIO_OVER_CHAPTER_REASON + "introdb, season_audio"
        if chromaprint == "absent":
            assert (decision.status, decision.markers) == (DecisionStatus.NO_EVIDENCE, ())
            assert decision.proposed == Marker(MarkerType.INTRO, 0, 60_000, ("chapters",))
        else:
            assert decision.status is DecisionStatus.DECIDED
            assert decision.markers == (Marker(MarkerType.INTRO, 300_000, 390_000, ("introdb", "season_audio")),)

    def test_a_stored_credit_text_answer_this_job_cant_repeat_leaves_the_overruling_intro(self, store, show):
        # Season audio runs here and credit text doesn't: only what credit text decided is decided again without it.
        (path,) = show(1, 1)
        rec = record(store, path)
        store.set_frame_rate(rec.id, None, identity=(rec.size, rec.mtime_ns))
        intro_chapter = chapter_candidates(_chapter_probe(60_000, at_ms=0))
        store.replace_evidence(rec.id, Source.CHAPTERS, intro_chapter, version=CHAPTER_RULES_VERSION)
        store.replace_evidence(rec.id, Source.INTRODB, [Candidate(MarkerType.INTRO, 300_000, 390_000, Source.INTRODB)])
        audio = Candidate(MarkerType.INTRO, 300_000, 390_000, Source.SEASON_AUDIO, 1.0, "2/2")
        store.replace_evidence(rec.id, Source.SEASON_AUDIO, [audio])
        roll = Candidate(MarkerType.CREDITS, DUR - 60_000, None, Source.CREDITS_TEXT)
        store.replace_evidence(rec.id, Source.CREDITS_TEXT, [roll])
        ctx = _ctx(store, _registry(path, ServerType.PLEX), settings_raw=SEASON_RAW, detectors=(season_spec(),))
        ctx.credits_text = TextDetState.ABSENT

        decision = intro_passes.decide_from_stored(ctx, rec, frozenset({MarkerType.INTRO}))[MarkerType.INTRO]

        assert decision.reason == AUDIO_OVER_CHAPTER_REASON + "introdb, season_audio"
        assert decision.markers == (Marker(MarkerType.INTRO, 300_000, 390_000, ("introdb", "season_audio")),)

    def test_no_chromaprint_registers_no_detector(self, loguru_caplog):
        settings = load_global(validate_global({}, None)[0])
        with patch.object(season, "chromaprint_ffmpeg", return_value=None):
            assert season.season_audio_spec("/usr/local/bin/ffmpeg") is None
            assert (
                pipeline_setup.default_local_detectors(
                    settings, type("Cfg", (), {"ffmpeg_path": "/usr/local/bin/ffmpeg"})()
                )
                == ()
            )
        assert "chromaprint" in loguru_caplog.text

    def test_season_audio_switched_off_registers_no_detector(self):
        settings = load_global(validate_global({"sources": [{"id": "season_audio", "enabled": False}]}, None)[0])
        with patch.object(season, "chromaprint_ffmpeg", return_value="/ffmpeg") as found:
            assert pipeline_setup.default_local_detectors(settings, type("Cfg", (), {"ffmpeg_path": "/ffmpeg"})()) == ()
        found.assert_not_called()

    def test_season_audio_on_with_chromaprint_registers_the_detector(self):
        settings = load_global(validate_global({}, None)[0])
        with patch.object(season, "chromaprint_ffmpeg", return_value="/usr/lib/jellyfin-ffmpeg/ffmpeg") as found:
            (spec,) = pipeline_setup.default_local_detectors(settings, type("Cfg", (), {"ffmpeg_path": "/x/ffmpeg"})())
        found.assert_called_once_with("/x/ffmpeg")
        assert spec.source is Source.SEASON_AUDIO


class TestConcurrentChanges:
    """The season step holds only its own file's path lock: another file's newer state must win."""

    def test_a_sibling_replaced_while_another_episodes_step_probes_it_keeps_its_new_file(self, store, tmp_path):
        folder = tmp_path / "media" / "tv" / "Show {tvdb-1}" / "Season 01"
        folder.mkdir(parents=True)
        e1, e2, e3 = (str(folder / f"Show - S01E{e:02d}.mkv") for e in (1, 2, 3))
        for i, path in enumerate((e1, e2, e3), 1):
            _write(path, 100 + i)

        def probe(path, **kwargs):  # the old E2 has a 10 s intro at 30 s, the new release a 35 s intro at 60 s
            start, length = (30_000, 10_000) if os.path.getsize(path) < 500 else (60_000, 35_000)
            chapters = (
                Chapter(0, start, "C1"),
                Chapter(start, start + length, "Intro"),
                Chapter(start + length, None, "C2"),
            )
            return MediaProbe(DUR, chapters)

        a_read, a_go, b_stored, b_go = (threading.Event() for _ in range(4))
        real_identity = season.disk_identity
        calls = {"A": 0, "B": 0}

        def identity(path):
            found = real_identity(path)
            name = threading.current_thread().name
            if path == e2 and name in calls:
                calls[name] += 1
                if name == "A" and calls["A"] == 2:  # A re-read E2's identity after probing the old file
                    a_read.set()
                    a_go.wait(10)
                elif name == "B" and calls["B"] == 1:  # B stored the new E2 and reached its own season step
                    b_stored.set()
                    b_go.wait(10)
            return found

        ctx = _ctx(store, _registry(e1, ServerType.PLEX), settings_raw=SEASON_RAW)
        results = {}
        pubs = {"plex-1": ready_publisher()}
        with (
            patch.object(pipeline, "probe_media", side_effect=probe),
            patch.object(season_members, "probe_media", side_effect=probe),
            patched_publisher_for(side_effect=lambda server, cfg, **kw: pubs.get(cfg.id)),
            patch.object(season_members, "disk_identity", side_effect=identity),
        ):
            a = threading.Thread(name="A", target=lambda: results.update(a=pipeline.check_item(_item(e1), ctx=ctx)))
            a.start()
            assert a_read.wait(10)
            _write(e2, 999)
            b = threading.Thread(name="B", target=lambda: results.update(b=pipeline.check_item(_item(e2), ctx=ctx)))
            b.start()
            assert b_stored.wait(10)
            a_go.set()
            a.join(10)
            b_go.set()
            b.join(10)
        rec = store.get_file(e2)
        st = os.stat(e2)
        assert (rec.size, rec.mtime_ns) == (st.st_size, st.st_mtime_ns)
        assert store.get_markers(rec.id)[MarkerType.INTRO][0] == Marker(MarkerType.INTRO, 60_000, 95_000, ("chapters",))

    def test_a_sibling_replaced_while_the_season_is_fingerprinted_makes_the_answer_due_again(self, store, tmp_path):
        folder = tmp_path / "media" / "tv" / "Show {tvdb-1}" / "Season 01"
        folder.mkdir(parents=True)
        paths = [str(folder / f"Show - S01E{e:02d}.mkv") for e in (1, 2, 3)]
        for i, path in enumerate(paths):
            _write(path, 100 + i)
        intro = noise(500, 240)

        def planted(seed, at):
            body = noise(seed, 3_000)
            body[at : at + 240] = intro
            return body

        a_pts, old_b, new_b, c_pts = planted(1, 300), planted(2, 400), planted(22, 1_400), planted(3, 700)
        current = {paths[0]: a_pts, paths[1]: old_b, paths[2]: c_pts}
        ctx = _ctx(store, _registry(paths[0], ServerType.PLEX), settings_raw=SEASON_RAW, detectors=(season_spec(),))
        for path in paths[:2]:
            record(store, path, season_key=str(folder))
        real_ensure = fingerprint.ensure_fingerprint
        replaced = []

        def ensure(store_, rec_, **kwargs):
            if rec_.canonical_path == paths[2] and not replaced:
                # While A's worker fingerprints C, B is replaced (the intro two minutes later) and B's own run
                # fingerprints the new file.
                replaced.append(True)
                _write(paths[1], 555)
                current[paths[1]] = new_b
                b_new = record(store, paths[1], season_key=str(folder))
                real_ensure(store_, b_new, **kwargs)
            return real_ensure(store_, rec_, **kwargs)

        with (
            patch.object(fingerprint, "compute_fingerprint", side_effect=lambda path, d, **kw: current[path]),
            patch.object(season, "ensure_fingerprint", side_effect=ensure),
            patch.object(season_members, "probe_media", return_value=MediaProbe(DUR, ())),
            patch.object(season, "chromaprint_ffmpeg", return_value="/ffmpeg"),
        ):
            a = store.get_file(paths[0])
            _detect_and_store(ctx, a)
            b = store.get_file(paths[1])
            cached = store.get_season_pair(a.id, b.id, season_clock.PAIR_RUNS_VERSION)
            assert cached is None or cached == [tuple(r) for r in matcher.pair_runs(a_pts, new_b)]
            assert season.season_audio_due(a, ctx) is True
            (b_intro,) = _detect_and_store(ctx, b)
            (a_intro,) = _detect_and_store(ctx, a)
        assert abs(b_intro.start_ms - 1_400 * POINT_S * 1000) <= 500 and b_intro.origin == "2/2"
        assert abs(a_intro.start_ms - 300 * POINT_S * 1000) <= 500 and a_intro.origin == "2/2"
        assert season.season_audio_due(a, ctx) is False


class TestSiblingsAnotherWorkerIsFingerprinting:
    """Several workers on one season each walked the siblings in the same order and waited on whichever one another of
    them was reading, while files nobody had were left to fingerprint."""

    @staticmethod
    def _detect_while_held(store, paths, held, *, before_release=lambda _rec: None, cancel_check=None):
        """Run the first episode's step while ``held``'s fingerprint lock is taken; release it once the step has done
        everything else. Returns what ffmpeg ran on by then and in all, what matching saw, and the step's errors."""
        records = {path: record(store, path) for path in paths}
        seen: list[tuple[list[str], list[str]]] = []
        errors: list[Exception] = []
        real_match = season.match_season

        def match(ctx, rec, members, points, **kwargs):
            seen.append((list(members), list(points)))
            return real_match(ctx, rec, members, points, **kwargs)

        def detect():
            try:
                ctx = season_context(store, paths[0])
                season.detect_season_audio(records[paths[0]], ctx=ctx, cancel_check=cancel_check)
            except Exception as exc:
                errors.append(exc)

        with Audio() as audio, patch.object(season, "match_season", side_effect=match):
            thread = threading.Thread(target=detect, daemon=True)
            with fingerprint._FILE_LOCKS.hold(records[held].id):
                thread.start()
                wait_for(lambda: len(audio.computed) == len(paths) - 1)
                assert thread.is_alive()
                computed_while_held = list(audio.computed)
                before_release(records[held])
                if cancel_check is not None:
                    thread.join(10)
                    assert not thread.is_alive()
            thread.join(10)
        assert not thread.is_alive()
        return computed_while_held, audio.computed, seen, errors

    def test_the_others_are_fingerprinted_first_and_matching_sees_them_in_the_same_order(self, store, show):
        e1, e2, e3, e4 = paths = show(1, 4)

        while_held, computed, seen, errors = self._detect_while_held(store, paths, e2)

        assert errors == []
        assert while_held == [e1, e3, e4]
        assert computed == [e1, e3, e4, e2]
        assert seen == [(paths, paths)]

    def test_a_held_sibling_its_holder_fingerprinted_is_read_from_the_cache(self, store, show):
        e1, e2, e3 = paths = show(1, 3)

        def cache(rec):
            assert store.set_fingerprint(
                rec.id, size=rec.size, mtime_ns=rec.mtime_ns, window=fingerprint.WINDOW, start_s=0.0,
                length_s=fingerprint.window_s(DUR), algorithm=fingerprint.ALGORITHM, points=fake_points(e2).tobytes(),
            )  # fmt: skip

        _, computed, seen, errors = self._detect_while_held(store, paths, e2, before_release=cache)

        assert errors == []
        assert computed == [e1, e3]
        assert seen == [(paths, paths)]

    def test_a_cancel_ends_the_wait_for_a_held_sibling(self, store, show):
        e1, e2, e3 = paths = show(1, 3)
        cancelled = threading.Event()

        _, computed, seen, errors = self._detect_while_held(
            store, paths, e2, before_release=lambda _rec: cancelled.set(), cancel_check=cancelled.is_set
        )

        assert [type(e) for e in errors] == [pipeline_context.DetectorUnavailableError]
        assert str(errors[0]) == "cancelled"
        assert computed == [e1, e3]
        assert seen == []


class TestUnreadableMembers:
    """A member ffprobe can't read isn't probed again on every sibling's checking thread (up to 60 s each)."""

    @pytest.mark.parametrize("failure", ["probe-error", "no-duration"])
    def test_it_is_probed_again_after_a_day_or_once_it_changes(self, store, show, failure):
        e1, e2, e3 = show(1, 3)
        clock = [datetime(2026, 9, 13, 12, 0, tzinfo=UTC)]
        ctx = _ctx(store, _registry(e1, ServerType.PLEX), settings_raw=SEASON_RAW, now=lambda: clock[0])
        probed = []

        def probe(path, **kwargs):
            probed.append(path)
            if path == e2 and os.path.getsize(path) < 500:
                if failure == "probe-error":
                    raise ProbeError("ffprobe timed out")
                return MediaProbe(None, ())
            return _chapter_probe(10_000)

        def step():
            probed.clear()
            season_members.season_intro_chapter_limit(ctx, e1)
            return probed.count(e2)

        with patch.object(season_members, "probe_media", side_effect=probe):
            assert step() == 1 and store.get_file(e2) is None
            assert step() == 0
            clock[0] += timedelta(hours=23, minutes=59)
            assert step() == 0
            clock[0] += timedelta(minutes=1)
            assert step() == 1  # a day later
            assert step() == 0
            _write(e2, 600)  # a new release: readable now
            assert step() == 1
        assert store.get_file(e2).size == 600

    def test_the_entry_of_a_member_deleted_since_is_forgotten_once_it_stops_counting(self, store, show):
        e1, e2 = show(1, 2)
        clock = [datetime(2026, 9, 13, 12, 0, tzinfo=UTC)]
        ctx = _ctx(store, _registry(e1, ServerType.PLEX), settings_raw=SEASON_RAW, now=lambda: clock[0])

        def probe(path, **kwargs):
            if path != e1:
                raise ProbeError("ffprobe timed out")
            return _chapter_probe(10_000)

        with patch.object(season_members, "probe_media", side_effect=probe):
            season_members.season_intro_chapter_limit(ctx, e1)
            assert count_rows(store, "member_probe_failures") == 1
            os.remove(e2)  # never probed, or recorded, again
            e3 = e2.replace("E02", "E03")
            _write(e3, 103)  # a new episode the season step can't read either
            clock[0] += timedelta(days=1, minutes=1)
            season_members.season_intro_chapter_limit(ctx, e1)
        assert store.member_probe_failed_at(FileIdentity(e3, *on_disk_identity(e3))) == clock[0]
        assert count_rows(store, "member_probe_failures") == 1  # E2's entry went with E3's write

    def test_a_forced_re_detect_probes_it_again_within_the_day(self, store, show):
        e1, e2, _ = show(1, 3)
        registry = _registry(e1, ServerType.PLEX)
        network_down = [True]
        probed = []

        def probe(path, **kwargs):
            probed.append(path)
            if path == e2 and network_down[0]:
                raise ProbeError("ffprobe timed out")
            return _chapter_probe(10_000)

        with patch.object(season_members, "probe_media", side_effect=probe):
            season_members.season_intro_chapter_limit(_ctx(store, registry, settings_raw=SEASON_RAW), e1)
            network_down[0] = False
            probed.clear()
            season_members.season_intro_chapter_limit(_ctx(store, registry, settings_raw=SEASON_RAW), e1)
            assert e2 not in probed
            season_members.season_intro_chapter_limit(_ctx(store, registry, settings_raw=SEASON_RAW, force=True), e1)
        assert probed == [e2] and store.get_file(e2) is not None

    def test_a_member_its_own_run_recorded_is_read_by_a_siblings_step_within_the_day(self, store, show):
        e1, e2, e3 = show(1, 3)
        ctx = _ctx(store, _registry(e1, ServerType.PLEX), settings_raw=SEASON_RAW)
        lengths = {e1: 10_000, e2: 12_000, e3: 14_000}

        def season_probe(path, **kwargs):  # the season step can't read E2 (a network blip)
            if path == e2:
                raise ProbeError("ffprobe timed out")
            return _chapter_probe(lengths[path])

        with patch.object(season_members, "probe_media", side_effect=season_probe):
            before = season_members.season_intro_chapter_limit(ctx, e1)
            assert store.get_file(e2) is None and before is None  # E1 has one other intro chapter: no limit
            _run(ctx, e2, {"plex-1": ready_publisher()}, probe_effect=lambda path, **kw: _chapter_probe(lengths[path]))
            after = season_members.season_intro_chapter_limit(ctx, e1)
        assert after == 43_000  # E2's 12 s and E3's 14 s: E2's own run recorded it, so the failure doesn't apply

    def test_a_member_replaced_while_it_is_probed_is_not_remembered_as_unreadable(self, store, show):
        e1, e2 = show(1, 2)
        ctx = _ctx(store, _registry(e1, ServerType.PLEX), settings_raw=SEASON_RAW)
        answers = iter([ProbeError("the file was being written"), _chapter_probe(10_000)])

        def probe(path, **kwargs):
            if path != e2:
                return _chapter_probe(10_000)
            answer = next(answers)
            if isinstance(answer, Exception):
                os.utime(path, ns=(5, 5))
                raise answer
            return answer

        with patch.object(season_members, "probe_media", side_effect=probe):
            season_members.season_intro_chapter_limit(ctx, e1)
            assert store.get_file(e2) is None
            season_members.season_intro_chapter_limit(ctx, e1)
        assert store.get_file(e2) is not None
