"""The season step's end-picture check: what it decodes, stores and reads again."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator import shutdown
from media_preview_generator.marker_types import FileIdentity, Source
from media_preview_generator.markers import (
    pipeline_detectors,
    pipeline_facts,
)
from media_preview_generator.markers.audio import (
    POINT_S,
    season,
    season_files,
    season_members,
)
from media_preview_generator.markers.store_rows import CachedShare, EndPictureKey
from media_preview_generator.servers.base import ServerType
from tests.markers.audio.helpers import (
    SEASON_RAW,
    Audio,
    early_points,
    season_spec,
)
from tests.markers.audio.season_helpers import (
    _detect_and_store,
    _early_ms,
    _end_picture_keys,
    _evidence,
    _store_fingerprint,
    season_context,
)
from tests.markers.audio.store_helpers import record
from tests.markers.fakes import ready_publisher
from tests.markers.pipeline_helpers import _ctx, _registry, _run
from tests.markers.store_seeds import set_detector_run


def _store_as_run_by(store, ctx, path, version):
    """Make the file's stored run the one detector ``version`` would have stored over the same season files."""
    rec = store.get_file(path)
    view = season_members.SeasonView(ctx, path)
    stored = store.get_detector_run(rec.id, Source.SEASON_AUDIO)
    current = view.signature(path)
    assert current in stored
    older = stored.replace(current, view.signature(path, version=version), 1)
    set_detector_run(store, rec.id, Source.SEASON_AUDIO, older)


class TestEndPictureCheck:
    """The season step's end-picture check in the app: decoded on a worker, its shares cached in markers.db."""

    def test_an_early_intro_needs_a_worker_until_its_end_picture_is_checked(self, store, show):
        e1, e2, e3 = show(1, 3)
        ctx = season_context(store, e1)
        with Audio(points=early_points) as audio:
            _run(ctx, e1, {"plex-1": ready_publisher()}, stage="process")  # fingerprints the season, checks e1
            assert {c[:2] for c in audio.compared} == {(e1, e2), (e1, e3)}
            assert season.season_audio_needs_worker(store.get_file(e1), ctx) is False
            assert season.season_audio_needs_worker(store.get_file(e2), ctx) is True  # e2's own isn't checked
            audio.compared.clear()
            assert _run(ctx, e2, {"plex-1": ready_publisher()})[0] is None  # handed to a worker, nothing decoded
            assert audio.compared == []
            _run(ctx, e2, {"plex-1": ready_publisher()}, stage="process")
            assert {c[:2] for c in audio.compared} == {(e2, e1), (e2, e3)}
            assert season.season_audio_needs_worker(store.get_file(e2), ctx) is False
        (cand,) = _evidence(store, e2, Source.SEASON_AUDIO)
        assert abs(cand.start_ms - _early_ms(e2)) <= 500

    def test_the_check_compares_this_episodes_stretch_with_its_partners_at_their_aligned_offsets(self, store, show):
        e1, e2, e3 = show(1, 3)
        with Audio(points=early_points) as audio:
            _run(season_context(store, e1), e1, {"plex-1": ready_publisher()}, stage="process")
        (cand,) = _evidence(store, e1, Source.SEASON_AUDIO)
        by_partner = {partner: (start, end, offset) for _t, partner, start, end, offset in audio.compared}
        for partner in (e2, e3):
            start, end, offset = by_partner[partner]
            assert (round(start * 1000), round(end * 1000)) == (cand.start_ms, cand.end_ms)
            assert offset == pytest.approx((_early_ms(partner) - _early_ms(e1)) / 1000, abs=POINT_S)

    def test_an_answer_checked_on_each_vendors_own_scaler_is_due_and_decoded_again_on_the_one_scaler(
        self, store, show, monkeypatch
    ):
        # Season audio v8, end-picture check 2: a share measured with scale_cuda, scale_vaapi or
        # swscale's bicubic isn't read back, and the answer resting on it is due again.
        e1, _e2, _e3 = show(1, 3)
        with Audio(points=early_points) as audio:
            with monkeypatch.context() as before:
                before.setattr(season_files, "SEASON_AUDIO_VERSION", 7)
                before.setattr(season.end_picture, "CHECK_VERSION", 1)
                before.setattr(season_files, "SEASON_AUDIO_ANSWER_VERSION", 7)
                _run(season_context(store, e1), e1, {"plex-1": ready_publisher()}, stage="process")
            _store_as_run_by(store, season_context(store, e1), e1, 7)
            checked_before = sorted(audio.compared)
            audio.compared.clear()
            rec = store.get_file(e1)
            assert (
                pipeline_detectors._detector_due(season_context(store, e1), rec, season_spec()) is False
            )  # held until a redo
            ctx = season_context(store, e1, redo_older=True)
            assert pipeline_detectors._detector_due(ctx, rec, season_spec()) is True
            assert season.season_audio_needs_worker(rec, ctx) is True  # its end picture is unchecked again
            assert _detect_and_store(ctx, rec)
        assert len(checked_before) == 2 and sorted(audio.compared) == checked_before

    @pytest.mark.parametrize(("bumped", "share_unchecked"), [("check", True), ("season", False)])
    def test_either_version_bumped_alone_makes_the_answer_due(self, store, show, monkeypatch, bumped, share_unchecked):
        # An answer carries both versions (SEASON_AUDIO_ANSWER_VERSION): a new check alone makes it due with its end
        # pictures unchecked (a worker decodes them again), a new season audio version alone re-runs it on the cached
        # shares, decoding nothing.
        e1, e2, e3 = show(1, 3)
        with Audio(points=early_points) as audio:
            _run(season_context(store, e1), e1, {"plex-1": ready_publisher()}, stage="process")
            audio.compared.clear()
            if bumped == "check":
                monkeypatch.setattr(season.end_picture, "CHECK_VERSION", season.end_picture.CHECK_VERSION + 1)
                raised = season_files.season_answer_version(
                    season_files.SEASON_AUDIO_VERSION, season.end_picture.CHECK_VERSION
                )
                monkeypatch.setattr(season_files, "SEASON_AUDIO_ANSWER_VERSION", raised)
            else:
                _store_as_run_by(store, season_context(store, e1), e1, season_files.SEASON_AUDIO_VERSION - 1)
                raised = season_files.season_answer_version(
                    season_files.SEASON_AUDIO_VERSION + 1, season.end_picture.CHECK_VERSION
                )
                monkeypatch.setattr(season_files, "SEASON_AUDIO_ANSWER_VERSION", raised)
            held = season_context(store, e1)
            assert pipeline_facts.answer_from_another_version(held, store.get_file(e1), season_spec()) is False
            # A normal run holds it: the season's files are the same, only the code is newer.
            assert pipeline_detectors._detector_due(held, store.get_file(e1), season_spec()) is False
            ctx = season_context(store, e1, redo_older=True)
            rec = store.get_file(e1)
            assert pipeline_detectors._detector_due(ctx, rec, season_spec()) is True
            assert season.season_audio_needs_worker(rec, ctx) is share_unchecked
            _detect_and_store(ctx, rec)
        decoded_again = {(e1, e2), (e1, e3)} if share_unchecked else set()
        assert {c[:2] for c in audio.compared} == decoded_again

    def test_a_checked_share_is_read_from_markers_db_and_not_decoded_again(self, store, show):
        e1, e2, e3 = show(1, 3)
        ctx = season_context(store, e1)
        with Audio(points=early_points, share=lambda *_a: 0.8) as audio:
            _run(ctx, e1, {"plex-1": ready_publisher()}, stage="process")
            (first,) = _evidence(store, e1, Source.SEASON_AUDIO)
            asked = list(audio.compared)
            rec = store.get_file(e1)
            _detect_and_store(ctx, rec)
        assert audio.compared == asked and len(asked) == 2
        (again,) = _evidence(store, e1, Source.SEASON_AUDIO)
        assert (again.start_ms, again.end_ms) == (first.start_ms, first.end_ms)
        for _t, partner, start, end, offset in asked:
            key = EndPictureKey(
                rec.id, store.get_file(partner).id, round(start * 1000), round(end * 1000), round(offset * 1000)
            )
            assert store.get_end_picture(key, season.end_picture.CHECK_VERSION) == CachedShare(0.8)

    @pytest.mark.parametrize(("shares", "found"), [((1.0, 0.5), True), ((0.8, 0.5), False)])
    def test_the_intro_holds_when_the_median_share_is_at_least_75_percent(self, store, show, shares, found):
        e1, e2, e3 = show(1, 3)
        by_partner = {e2: shares[0], e3: shares[1]}
        with Audio(points=early_points, share=lambda _t, partner, *_a: by_partner[partner]):
            _run(season_context(store, e1), e1, {"plex-1": ready_publisher()}, stage="process")
        assert bool(_evidence(store, e1, Source.SEASON_AUDIO)) is found

    @pytest.mark.parametrize(("shares", "found"), [((1.0, 1.0, 0.17), True), ((1.0, 0.17, 0.17), False)])
    def test_one_partner_from_another_release_doesnt_sink_the_intro(self, store, show, shares, found):
        e1, e2, e3, e4 = show(1, 4)
        by_partner = {e2: shares[0], e3: shares[1], e4: shares[2]}
        with Audio(points=early_points, share=lambda _t, partner, *_a: by_partner[partner]):
            _run(season_context(store, e1), e1, {"plex-1": ready_publisher()}, stage="process")
        assert bool(_evidence(store, e1, Source.SEASON_AUDIO)) is found

    def test_a_partner_that_cant_be_compared_is_stored_and_doesnt_count(self, store, show):
        e1, e2, e3 = show(1, 3)
        by_partner = {e2: None, e3: 0.9}
        with Audio(points=early_points, share=lambda _t, partner, *_a: by_partner[partner]) as audio:
            _run(season_context(store, e1), e1, {"plex-1": ready_publisher()}, stage="process")
        assert _evidence(store, e1, Source.SEASON_AUDIO)
        stored = [
            store.get_end_picture(
                EndPictureKey(
                    store.get_file(t).id, store.get_file(p).id, round(s * 1000), round(e * 1000), round(o * 1000)
                ),
                season.end_picture.CHECK_VERSION,
            )
            for t, p, s, e, o in audio.compared
        ]
        assert sorted(stored, key=lambda c: c.share is None) == [CachedShare(0.9), CachedShare(None)]

    def test_a_stalled_read_gives_no_answer_this_time_and_stores_nothing(self, store, show):
        e1, e2, e3 = show(1, 3)
        ctx = season_context(store, e1)

        def stalled(*_args):
            raise season.end_picture.CheckUnavailableError("2 earlier ffprobes are still stuck")

        with Audio(points=early_points, share=stalled):
            _run(ctx, e1, {"plex-1": ready_publisher()}, stage="process")
            rec = store.get_file(e1)
            assert _evidence(store, e1, Source.SEASON_AUDIO) == []
            assert store.get_detector_run(rec.id, Source.SEASON_AUDIO) is None
            assert season.season_audio_needs_worker(rec, ctx) is True  # still unchecked: the next run decodes

    def test_the_worker_s_gpu_and_the_job_s_cancel_reach_the_decode(self, store, show):
        e1, _e2, _e3 = show(1, 3)
        ctx = season_context(store, e1)
        cancel = MagicMock(return_value=False)
        paused = MagicMock(return_value=False)
        flag = MagicMock()
        with Audio(points=early_points) as audio, patch.object(season.end_picture, "Reader") as reader:
            reader.return_value.share.return_value = 1.0
            rec = record(store, e1)
            pipeline_detectors.run_detector(
                ctx, rec, season_spec(), gpu="NVIDIA", gpu_device_path="cuda:0", phase=lambda _t: None,
                cancel_check=cancel, pause_check=paused, ffmpeg_threads=3, fallback_callback=flag,
            )  # fmt: skip
        assert reader.call_args.kwargs == {
            "ffmpeg": ctx.config.ffmpeg_path, "gpu": "NVIDIA", "gpu_device_path": "cuda:0", "cancel_check": cancel,
            "pause_check": paused, "ffmpeg_threads": 3, "fallback_callback": flag, "progress_callback": None,
        }  # fmt: skip
        assert reader.return_value.share.call_count == 2
        # Every fingerprint the step made ran with the global pause, at FFmpeg's own thread count: chromaprint is CPU
        # work even on a GPU worker (the GPU's ffmpeg_threads went to the end-picture decode above), as previews' CPU
        # work is never capped by a GPU's value.
        assert len(audio.worker) == 3
        assert audio.worker == [{"pause_check": paused, "ffmpeg_threads": None}] * 3

    def test_the_workers_progress_callback_reaches_every_fingerprint_and_the_end_picture_reader(self, store, show):
        e1, _e2, _e3 = show(1, 3)
        sentinel = MagicMock()
        with Audio(points=early_points) as audio, patch.object(season.end_picture, "Reader") as reader:
            reader.return_value.share.return_value = 1.0
            rec = record(store, e1)
            season.detect_season_audio(rec, ctx=season_context(store, e1), progress_callback=sentinel)
        assert reader.call_args.kwargs["progress_callback"] is sentinel
        assert len(audio.progress) == 3
        for make in audio.progress:
            make(60.0, time.monotonic).update(30.0)  # the factory's step reports through the worker's callback
        # The other episodes' fingerprints are one step: 1 of 2 half done, then 2 of 2 half done.
        assert [call.args[:3] for call in sentinel.call_args_list] == [(p, 30.0, 60.0) for p in (50.0, 25.0, 75.0)]

    def test_a_cpu_workers_fingerprints_have_no_thread_cap(self, store, show):
        e1, _e2, _e3 = show(1, 3)
        ctx = season_context(store, e1)
        with Audio() as audio:
            rec = record(store, e1)
            pipeline_detectors.run_detector(
                ctx, rec, season_spec(), gpu=None, gpu_device_path=None, phase=lambda _t: None, cancel_check=None,
                pause_check=None, ffmpeg_threads=None,
            )  # fmt: skip
        assert [run["ffmpeg_threads"] for run in audio.worker] == [None] * 3

    def test_intros_after_the_first_30_s_are_never_decoded(self, store, show):
        e1, _e2, _e3 = show(1, 3)
        with Audio() as audio:  # fake_points: the intros start at 37, 64 and 88 s
            _run(season_context(store, e1), e1, {"plex-1": ready_publisher()}, stage="process")
        assert audio.compared == [] and _evidence(store, e1, Source.SEASON_AUDIO)

    @staticmethod
    def _clocked(store, path, clock, *, force=False):
        return _ctx(
            store, _registry(path, ServerType.PLEX), detectors=(season_spec(),), settings_raw=SEASON_RAW, force=force,
            now=lambda: clock[0],
        )  # fmt: skip

    @staticmethod
    def _unreadable(*paths, then=1.0):
        """A share that fails to read ``paths`` (the episode or a partner) while they are in the set."""
        unreadable = set(paths)

        def share(target, partner, *_args):
            for path in (target, partner):
                if path in unreadable:
                    raise season.end_picture.ReadFailedError(path, f"ffmpeg exited 1 decoding {path} on the CPU")
            return then

        return unreadable, share

    @pytest.mark.parametrize("stopping", [True, False], ids=["app-stopping", "app-running"])
    def test_an_end_picture_read_that_failed_because_the_app_stopped_is_not_remembered(self, store, show, stopping):
        e1, _e2, _e3 = show(1, 3)
        clock = [datetime(2026, 9, 13, tzinfo=UTC)]
        _, share = self._unreadable(e1)
        shutdown._shutting_down = stopping
        with Audio(points=early_points, share=share):
            _run(self._clocked(store, e1, clock), e1, {"plex-1": ready_publisher()}, stage="process")
        rec = store.get_file(e1)
        failed_at = store.end_picture_failed_at(FileIdentity(e1, rec.size, rec.mtime_ns))
        assert (failed_at is None) is stopping

    def test_an_episode_that_couldnt_be_read_is_never_a_pass_and_is_read_again_after_a_day(self, store, show):
        # The reviewer's repro: one unreadable read of an ident used to store "no frames" and pass it for good.
        e1, _e2, _e3 = show(1, 3)
        clock = [datetime(2026, 9, 13, tzinfo=UTC)]
        ctx = self._clocked(store, e1, clock)
        unreadable, share = self._unreadable(e1, then=0.0)  # read cleanly, its pictures differ: an ident
        with Audio(points=early_points, share=share) as audio:
            _run(ctx, e1, {"plex-1": ready_publisher()}, stage="process")
            rec = store.get_file(e1)
            assert store.get_detector_run(rec.id, Source.SEASON_AUDIO) is None  # no answer this time
            assert store.end_picture_failed_at(FileIdentity(e1, rec.size, rec.mtime_ns)) == clock[0]
            assert [key for key in _end_picture_keys(store) if key[0] == rec.id] == []  # nothing cached as a pass
            unreadable.clear()
            audio.compared.clear()
            clock[0] += timedelta(hours=23)
            # Within the day it isn't read again, and it still has no answer: given up on the checking thread.
            assert season.season_audio_needs_worker(rec, ctx) is False
            assert _run(ctx, e1, {"plex-1": ready_publisher()})[0] is not None
            assert audio.compared == [] and store.get_detector_run(rec.id, Source.SEASON_AUDIO) is None
            clock[0] += timedelta(hours=2)
            assert season.season_audio_needs_worker(rec, ctx) is True
            _run(ctx, e1, {"plex-1": ready_publisher()}, stage="process")
        assert audio.compared and store.get_detector_run(rec.id, Source.SEASON_AUDIO) is not None
        assert _evidence(store, e1, Source.SEASON_AUDIO) == []  # read at last: the ident is passed over

    def test_a_partner_that_couldnt_be_read_has_no_share_for_a_day_and_the_other_partner_decides(self, store, show):
        e1, e2, e3 = show(1, 3)
        clock = [datetime(2026, 9, 13, tzinfo=UTC)]
        ctx = self._clocked(store, e1, clock)
        _unreadable_now, share = self._unreadable(e2)
        with Audio(points=early_points, share=share) as audio:
            _run(ctx, e1, {"plex-1": ready_publisher()}, stage="process")
            assert _evidence(store, e1, Source.SEASON_AUDIO)  # e3's share of 1.0 decides
            rec2 = store.get_file(e2)
            assert store.end_picture_failed_at(FileIdentity(e2, rec2.size, rec2.mtime_ns)) == clock[0]
            audio.compared.clear()
            _run(ctx, e3, {"plex-1": ready_publisher()}, stage="process")
            # e3's partners are e1 and e2: e2 isn't read again (a bad partner held a worker for every sibling).
            assert [(t, p) for t, p, *_ in audio.compared] == [(e3, e1)]
            assert _evidence(store, e3, Source.SEASON_AUDIO)
            # e2's own run: its file couldn't be read lately, so it gives up without a worker.
            audio.compared.clear()
            assert season.season_audio_needs_worker(rec2, ctx) is False
            _run(ctx, e2, {"plex-1": ready_publisher()})
            assert audio.compared == [] and store.get_detector_run(rec2.id, Source.SEASON_AUDIO) is None

    @staticmethod
    def _gpu_times_out(path, cpu_reads):
        """A share whose GPU attempt times out on ``path``; the CPU attempt after it reads the file or fails too."""
        attempt = ["gpu"]

        def share(target, partner, *_args):
            if path in (target, partner):
                if attempt[0] == "gpu":
                    raise season.end_picture.ReadFailedError(
                        path, f"decoding {path} timed out after 120 s", gpu_attempt=True
                    )
                if not cpu_reads:
                    raise season.end_picture.ReadFailedError(path, f"decoding {path} timed out after 120 s")
            return 1.0

        return attempt, share

    @pytest.mark.parametrize("cpu_reads", [True, False], ids=["cpu-reads-it", "cpu-fails-too"])
    def test_a_gpu_attempt_that_fails_isnt_held_against_the_files_cpu_rerun(self, store, show, cpu_reads):
        # Seen in production (AV1 on a GPU without an AV1 decoder): the GPU's decode ran to the
        # 120 s limit, the file was remembered as unreadable, and the worker's CPU rerun a moment later was refused.
        e1, _e2, _e3 = show(1, 3)
        clock = [datetime(2026, 9, 13, tzinfo=UTC)]
        ctx = self._clocked(store, e1, clock)
        attempt, share = self._gpu_times_out(e1, cpu_reads)
        with Audio(points=early_points, share=share) as audio:
            _run(ctx, e1, {"plex-1": ready_publisher()}, stage="process")
            rec = store.get_file(e1)
            identity = FileIdentity(e1, rec.size, rec.mtime_ns)
            assert store.get_detector_run(rec.id, Source.SEASON_AUDIO) is None  # no answer from the GPU attempt
            assert store.end_picture_failed_at(identity) is None  # ... and nothing against the file
            assert season.season_audio_needs_worker(rec, ctx) is True
            attempt[0] = "cpu"
            audio.compared.clear()
            _run(ctx, e1, {"plex-1": ready_publisher()}, stage="process")
            assert audio.compared  # the CPU read it
        assert bool(_evidence(store, e1, Source.SEASON_AUDIO)) is cpu_reads
        assert store.end_picture_failed_at(identity) == (None if cpu_reads else clock[0])

    def test_a_partner_the_gpu_attempt_couldnt_read_isnt_remembered_and_the_other_partner_decides(self, store, show):
        e1, e2, _e3 = show(1, 3)
        ctx = season_context(store, e1)
        _attempt, share = self._gpu_times_out(e2, cpu_reads=True)
        with Audio(points=early_points, share=share):
            _run(ctx, e1, {"plex-1": ready_publisher()}, stage="process")
            assert _evidence(store, e1, Source.SEASON_AUDIO)  # e3's share of 1.0 decides
            rec2 = store.get_file(e2)
            assert store.end_picture_failed_at(FileIdentity(e2, rec2.size, rec2.mtime_ns)) is None
            assert season.season_audio_needs_worker(rec2, ctx) is True  # its own run isn't given up on

    def test_no_partner_that_could_be_read_leaves_no_answer(self, store, show):
        e1, e2, e3 = show(1, 3)
        _unreadable_now, share = self._unreadable(e2, e3)
        with Audio(points=early_points, share=share):
            _run(season_context(store, e1), e1, {"plex-1": ready_publisher()}, stage="process")
        rec = store.get_file(e1)
        assert store.get_detector_run(rec.id, Source.SEASON_AUDIO) is None and _end_picture_keys(store) == []
        for path in (e2, e3):
            member = store.get_file(path)
            assert store.end_picture_failed_at(FileIdentity(path, member.size, member.mtime_ns)) is not None

    def test_a_forced_re_detect_reads_every_share_and_failed_file_again(self, store, show):
        e1, e2, _e3 = show(1, 3)
        clock = [datetime(2026, 9, 13, tzinfo=UTC)]
        unreadable, share = self._unreadable(e2)
        with Audio(points=early_points, share=share) as audio:
            _run(self._clocked(store, e1, clock), e1, {"plex-1": ready_publisher()}, stage="process")
            first = list(audio.compared)
            unreadable.clear()
            audio.compared.clear()
            forced = self._clocked(store, e1, clock, force=True)
            rec = store.get_file(e1)
            assert season.season_audio_needs_worker(rec, forced) is True
            _detect_and_store(forced, rec)
        assert sorted(first) == sorted(audio.compared) and e2 in {p for _t, p, *_ in audio.compared}

    def test_a_lone_episode_needs_a_worker_for_its_previous_season_end_pictures_until_they_are_cached(
        self, store, show
    ):
        s1 = show(1, 3)
        (s2e1,) = show(2, 1)
        recs = [_store_fingerprint(store, path, early_points(path)) for path in (*s1, s2e1)]
        ctx = season_context(store, s2e1)
        # Every file is fingerprinted and no pair is slow: only the end pictures need the worker.
        assert season.season_audio_needs_worker(recs[-1], ctx) is True
        with Audio(points=early_points) as audio:
            _detect_and_store(ctx, recs[-1])
        assert audio.compared and {p for t, p, *_ in audio.compared if t == s2e1} <= set(s1)
        assert _evidence(store, s2e1, Source.SEASON_AUDIO_PREVIOUS)
        assert "previous_season" in store.get_detector_steps(recs[-1].id, Source.SEASON_AUDIO)
        assert season.season_audio_needs_worker(recs[-1], season_context(store, s2e1)) is False
