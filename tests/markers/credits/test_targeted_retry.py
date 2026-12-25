"""An episode whose tail gave no roll is read again around the online sources' credits start."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from media_preview_generator.markers.credits import detector, frames
from media_preview_generator.markers.credits.textdet_helper import TextDetShuttingDownError, TextDetUnavailableError
from media_preview_generator.markers.freeze import Freeze
from media_preview_generator.markers.models import Candidate, FileIdentity, MarkerType, Source
from media_preview_generator.markers.pipeline import DetectorAnswer
from media_preview_generator.markers.store import MarkerStore
from media_preview_generator.nodes import remote_ops
from tests.markers.credits.helpers import bright, caption, dark

# A 25-minute episode: its 450 s tail starts at 1050 s.
DURATION_MS = 1_500_000
ONLINE_S = 1346.0


def answer(start_s: float | None = None) -> detector.CreditsTextResult:
    return detector.CreditsTextResult(start_s, None, (), (), ())


@pytest.fixture
def no_probes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(frames, "container_start_s", lambda *a, **k: 0.0)
    monkeypatch.setattr(frames, "keyframe_thinning", lambda *a, **k: frames.KeyframeThinning())


def find(*, online_starts_s: tuple[float, ...] = (ONLINE_S,), is_episode: bool = True) -> detector.CreditsTextResult:
    return detector.find_credits(
        "/video/S01E01.mkv",
        duration_ms=DURATION_MS,
        is_episode=is_episode,
        ffmpeg="ffmpeg",
        detect_boxes=lambda _frames: [],
        gpu=None,
        gpu_device_path=None,
        read_text=None,
        online_starts_s=online_starts_s,
    )


def decode_video(monkeypatch: pytest.MonkeyPatch, frame_at) -> list[dict]:
    """Fake only the decode, so ``find_credits`` runs its real readings; returns every call's arguments.

    The keyframe readings see no text anywhere; ``frame_at(second)`` is what a reading at a fixed frame rate sees.
    """
    calls: list[dict] = []

    def decode_rows(_path, **kwargs):
        calls.append(kwargs)
        start_s, length_s = kwargs["start_s"], kwargs["length_s"]
        end_s = DURATION_MS / 1000.0 if length_s is None else start_s + length_s
        # A keyframe reading has no frame rate: a keyframe each second.
        step = 1.0 / (kwargs["fps"] or 1.0)
        shown = bright if kwargs["keyframes_only"] else frame_at
        return [shown(start_s + i * step) for i in range(int(round((end_s - start_s) / step)))]

    monkeypatch.setattr(frames, "decode_rows", decode_rows)
    return calls


def window(call: dict) -> tuple:
    """A decode's (start, length, keyframes only, frame rate, scale)."""
    return (call["start_s"], call["length_s"], call["keyframes_only"], call["fps"], call.get("scale", 1))


class TestFindCredits:
    def test_reads_around_the_online_start_when_the_tail_has_no_roll(self, monkeypatch, no_probes) -> None:
        decodes = decode_video(monkeypatch, lambda t: dark(t, 4) if t >= ONLINE_S else bright(t))
        assert find().start_s == pytest.approx(ONLINE_S, abs=1.0)
        # The tail's keyframes at 320x180 and 640x360, then 2 fps from 45 s before the online start to 80 s after it
        # and the roll's edge at 1 fps. No 640x360 reading after the answer: a later roll is no start near this one.
        assert [window(call) for call in decodes] == [
            (1050, None, True, None, 1),
            (1050, None, True, None, 2),
            (1301, 125, False, detector.ONLINE_READ_FPS, 1),
            (1326, 21, False, 1.0, 1),
        ]

    def test_both_sizes_are_read_at_the_online_start_when_it_holds_no_roll(self, monkeypatch, no_probes) -> None:
        decodes = decode_video(monkeypatch, bright)
        assert find().start_s is None
        assert [window(call) for call in decodes] == [
            (1050, None, True, None, 1),
            (1050, None, True, None, 2),
            (1301, 125, False, detector.ONLINE_READ_FPS, 1),
            (1301, 125, False, detector.ONLINE_READ_FPS, 2),
        ]

    def test_the_start_on_the_files_clock_is_read_when_the_first_holds_no_roll(self, monkeypatch, no_probes) -> None:
        # A 25 fps file: the credits are on its own clock, 1290.9 s, and the raw online start finds nothing there.
        decodes = decode_video(monkeypatch, lambda t: dark(t, 4) if 1291.0 <= t < 1300.0 else bright(t))
        find(online_starts_s=(ONLINE_S, 1290.9))
        starts = [window(call)[0] for call in decodes if call["fps"] == detector.ONLINE_READ_FPS]
        assert list(dict.fromkeys(starts)) == [ONLINE_S - 45.0, pytest.approx(1290.9 - 45.0)]

    def test_a_roll_at_the_first_start_reads_no_second(self, monkeypatch, no_probes) -> None:
        roll = Mock(side_effect=[answer(), answer(1351.0)])
        monkeypatch.setattr(detector, "_the_roll", roll)
        assert find(online_starts_s=(ONLINE_S, 1403.5)).start_s == 1351.0
        assert roll.call_count == 2

    def test_a_tail_answer_is_kept_without_reading_again(self, monkeypatch, no_probes) -> None:
        roll = Mock(return_value=answer(1300.0))
        monkeypatch.setattr(detector, "_the_roll", roll)
        assert find().start_s == 1300.0
        assert roll.call_count == 1

    @pytest.mark.parametrize(
        ("online_s", "episode"),
        [
            ((), True),  # no online start
            ((1000.0,), True),  # before the tail: the decision refuses a start there
            ((ONLINE_S,), False),  # a movie
        ],
        ids=["no-online-start", "before-the-tail", "movie"],
    )
    def test_no_second_reading_when_it_cannot_help(self, monkeypatch, no_probes, online_s, episode) -> None:
        roll = Mock(return_value=answer())
        monkeypatch.setattr(detector, "_the_roll", roll)
        assert find(online_starts_s=online_s, is_episode=episode).start_s is None
        assert roll.call_count == 1

    @pytest.mark.parametrize(
        ("start_s", "kept"),
        [
            (ONLINE_S - 10.0, True),
            (ONLINE_S + 10.0, True),
            (ONLINE_S - 10.1, False),
            # 14 s after the online start (Dragon Ball Super S03E07 in the live sample: 14 s into the ending song).
            (ONLINE_S + 14.0, False),
            (None, False),
        ],
    )
    def test_an_answer_counts_only_within_the_agreement_tolerance(self, monkeypatch, no_probes, start_s, kept) -> None:
        answers = iter([answer(), answer(start_s)])
        monkeypatch.setattr(detector, "_the_roll", lambda *_args, **_kwargs: next(answers))
        assert find().start_s == (start_s if kept else None)

    @pytest.mark.parametrize(
        "error",
        [frames.GpuDecodeError("gpu failed"), frames.ReadStalledError("stalled"), TextDetShuttingDownError("stopping")],
        ids=["gpu", "stalled", "shutting-down"],
    )
    def test_a_failure_that_is_the_files_is_raised(self, monkeypatch, no_probes, error) -> None:
        monkeypatch.setattr(detector, "_the_roll", Mock(side_effect=[answer(), error]))
        with pytest.raises(type(error)):
            find()

    @pytest.mark.parametrize(
        "error",
        [
            # Every frame of the window is slower than the keyframe reading: a timeout there isn't repeated daily.
            frames.DecodeTimeoutError("timed out"),
            # The keyframe reading read the file; no frames in the window add nothing to it.
            frames.GpuReadNothingError("no frames"),
            frames.NoDecoderError("no decoder"),
            frames.FrameDecodeError("bad frame"),
            TextDetUnavailableError("down"),
        ],
        ids=["timeout", "gpu-read-nothing", "no-decoder", "decode", "text-detection"],
    )
    def test_any_other_failure_keeps_nothing_found(self, monkeypatch, no_probes, error) -> None:
        monkeypatch.setattr(detector, "_the_roll", Mock(side_effect=[answer(), error]))
        assert find().start_s is None


class TestReadingWindow:
    def test_the_fps_reading_never_decodes_past_the_window(self, monkeypatch) -> None:
        calls: list[dict] = []

        def decode_rows(path, **kwargs):
            calls.append(kwargs)
            return []

        monkeypatch.setattr(frames, "decode_rows", decode_rows)
        detector._read_credits(
            "/video/S01E01.mkv", duration_ms=DURATION_MS, tail_start=1301.0, decode={"cancel_check": None,
            "pause_check": None}, thinning=frames.KeyframeThinning(), earliest_start_s=1336.0, show=lambda _t: None,
            scale=1, seen=(), decoded=None, sample_fps=2, window_end_s=1426.0,
        )  # fmt: skip
        (call,) = calls
        assert (call["start_s"], call["length_s"], call["fps"], call["keyframes_only"]) == (1301.0, 125.0, 2, False)
        assert (call["keep_every"], call["drop_non_key"]) == (None, False)


class _Settings(SimpleNamespace):
    def source_enabled(self, source_id: str) -> bool:
        return source_id not in self.off


@pytest.fixture
def ctx(tmp_path):
    store = MarkerStore(str(tmp_path / "markers.db"))
    now = datetime(2026, 12, 2, tzinfo=UTC)
    yield SimpleNamespace(
        config=SimpleNamespace(ffmpeg_path="ffmpeg"), force=False, store=store, now=lambda: now,
        run_memo=lambda _path: {}, settings=_Settings(credits_tv_s=None, credits_movie_s=None, off=set()),
    )  # fmt: skip
    store.close()


def _episode(ctx, *, season: str | None = "/tv/Show/Season 01", duration_ms: int = DURATION_MS):
    identity = FileIdentity("/tv/Show/Season 01/Show - S01E01.mkv", 100, 1)
    return ctx.store.upsert_file(identity, duration_ms=duration_ms, season_key=season, is_movie=season is None)


def _online(ctx, rec, source: Source, start_ms: int) -> None:
    ctx.store.replace_evidence(rec.id, source, [Candidate(MarkerType.CREDITS, start_ms, None, source)])


def _nothing_found(ctx, rec, basis: str | None) -> None:
    ctx.store.replace_detector_answer(
        rec.id,
        {Source.CREDITS_TEXT: []},
        version=detector.CREDITS_TEXT_VERSION,
        run=None if basis is None else (Source.CREDITS_TEXT, basis),
    )


class TestServerCreditsSections:
    def test_every_server_section_made_for_the_file_in_start_order(self, ctx) -> None:
        rec = _episode(ctx)
        ctx.store.replace_evidence(rec.id, Source.SERVER_MARKERS, [
            Candidate(MarkerType.CREDITS, 1_400_000, DURATION_MS, Source.SERVER_MARKERS),
            Candidate(MarkerType.CREDITS, 1_300_000, 1_330_000, Source.SERVER_MARKERS),
            Candidate(MarkerType.CREDITS, 1_200_000, 1_230_000, Source.SERVER_MARKERS, stale=True),
            Candidate(MarkerType.INTRO, 10_000, 40_000, Source.SERVER_MARKERS),
        ])  # fmt: skip
        assert detector.server_credits_sections_ms(rec, ctx) == ((1_300_000, 1_330_000), (1_400_000, None))

    def test_none_when_the_server_markers_are_off(self, ctx) -> None:
        rec = _episode(ctx)
        ctx.settings.off = {"server_markers"}
        _online(ctx, rec, Source.SERVER_MARKERS, 1_300_000)
        assert detector.server_credits_sections_ms(rec, ctx) == ()

    def test_a_nothing_found_is_read_again_once_a_server_gives_sections(self, ctx) -> None:
        rec = _episode(ctx)
        _nothing_found(ctx, rec, detector.LOOK_BACK_BASIS)
        _online(ctx, rec, Source.SERVER_MARKERS, 1_300_000)
        assert detector.credits_text_due(rec, ctx) is True
        _nothing_found(ctx, rec, detector._nothing_found_basis((), ((1_300_000, None),)))
        assert detector.credits_text_due(rec, ctx) is False


class TestOnlineCreditsStart:
    def test_the_middle_answer_when_the_sources_agree(self, ctx) -> None:
        rec = _episode(ctx)
        _online(ctx, rec, Source.INTRODB, 1_346_000)
        _online(ctx, rec, Source.SKIPDB, 1_351_000)
        _online(ctx, rec, Source.THEINTRODB, 1_349_000)
        assert detector.online_credits_starts_ms(rec, ctx) == (1_349_000,)

    @pytest.mark.parametrize(
        ("skipdb_ms", "off", "season", "expected"),
        [
            (1_356_000, set(), "/tv/Show/Season 01", (1_356_000,)),  # 10 s apart: they agree (the later of two)
            (1_356_001, set(), "/tv/Show/Season 01", ()),  # more than 10 s apart
            (1_360_000, {"skipdb"}, "/tv/Show/Season 01", (1_346_000,)),  # a source turned off doesn't count
            (1_351_000, set(), None, ()),  # a movie
        ],
        ids=["agree", "disagree", "source-off", "movie"],
    )
    def test_disagreement_a_source_turned_off_and_movies(self, ctx, skipdb_ms, off, season, expected) -> None:
        rec = _episode(ctx, season=season)
        ctx.settings.off = off
        _online(ctx, rec, Source.INTRODB, 1_346_000)
        _online(ctx, rec, Source.SKIPDB, skipdb_ms)
        assert detector.online_credits_starts_ms(rec, ctx) == expected

    def test_a_start_before_the_tail_is_none(self, ctx) -> None:
        rec = _episode(ctx)
        _online(ctx, rec, Source.INTRODB, 1_049_000)
        assert detector.online_credits_starts_ms(rec, ctx) == ()
        ctx.settings.credits_tv_s = 600  # a longer window chosen in Settings reaches it
        assert detector.online_credits_starts_ms(rec, ctx) == (1_049_000,)

    @pytest.mark.parametrize(("start_ms", "expected"), [(2_249_000, ()), (2_250_000, (2_250_000,))])
    def test_a_long_episode_reads_only_inside_its_tail(self, ctx, start_ms, expected) -> None:
        # 45 minutes: the last quarter starts at 33:45, the 450 s tail at 37:30. Only the frames of the tail are read.
        rec = _episode(ctx, duration_ms=2_700_000)
        _online(ctx, rec, Source.SKIPDB, start_ms)
        assert detector.online_credits_starts_ms(rec, ctx) == expected

    @pytest.mark.parametrize(("start_ms", "expected"), [(299_000, ()), (300_000, (300_000,))])
    def test_a_short_episode_keeps_no_start_before_its_second_half(self, ctx, start_ms, expected) -> None:
        # 10 minutes: the 450 s tail starts at 2:30, but the decision keeps no credits before 5:00.
        rec = _episode(ctx, duration_ms=600_000)
        _online(ctx, rec, Source.SKIPDB, start_ms)
        assert detector.online_credits_starts_ms(rec, ctx) == expected

    @pytest.mark.parametrize(
        ("frame_rate", "sources", "expected"),
        [
            # IntroDB may have timed a film-rate release: on a 25 fps file the credits come 4.1 % sooner.
            (25.0, (Source.INTRODB,), (1_346_000, 1_290_869)),
            # ... or a 25 fps one: on a film-rate file they come 4.3 % later.
            (24000 / 1001, (Source.THEINTRODB,), (1_346_000, 1_403_485)),
            (24.0, (Source.INTRODB, Source.THEINTRODB), (1_346_000, 1_403_485)),
            # SkipDB's times are for a file of this length: no other clock.
            (25.0, (Source.SKIPDB,), (1_346_000,)),
            (25.0, (Source.INTRODB, Source.SKIPDB), (1_346_000,)),
            # No other release speed to be timed on, or a rate never probed.
            (29.97, (Source.INTRODB,), (1_346_000,)),
            (None, (Source.INTRODB,), (1_346_000,)),
        ],
        ids=["pal-introdb", "film-theintrodb", "24-both", "pal-skipdb", "pal-introdb-and-skipdb", "ntsc", "unprobed"],
    )
    def test_the_start_on_the_files_clock_follows_for_answers_timed_on_any_release(
        self, ctx, frame_rate, sources, expected
    ) -> None:
        rec = _episode(ctx)
        for source in sources:
            _online(ctx, rec, source, 1_346_000)
        if frame_rate is not None:
            ctx.store.set_frame_rate(rec.id, frame_rate, identity=(100, 1))
        assert detector.online_credits_starts_ms(rec, ctx) == expected

    @pytest.mark.parametrize(("frame_rate", "expected"), [(25.0, (1_457_263,)), (None, ())])
    def test_a_start_past_the_end_is_read_on_the_files_clock(self, ctx, frame_rate, expected) -> None:
        # IntroDB timed the longer film-rate release: its credits start after this 25 fps file ends.
        rec = _episode(ctx)
        _online(ctx, rec, Source.INTRODB, 1_519_500)
        if frame_rate is not None:
            ctx.store.set_frame_rate(rec.id, frame_rate, identity=(100, 1))
        assert detector.online_credits_starts_ms(rec, ctx) == expected

    def test_a_start_on_the_files_clock_outside_the_reading_is_left_out(self, ctx) -> None:
        # 1052 s is inside the 450 s tail (from 1050 s); 4.1 % sooner, on a 25 fps file, it isn't.
        rec = _episode(ctx)
        _online(ctx, rec, Source.INTRODB, 1_052_000)
        ctx.store.set_frame_rate(rec.id, 25.0, identity=(100, 1))
        assert detector.online_credits_starts_ms(rec, ctx) == (1_052_000,)


class TestDue:
    """A "nothing found" is read again once per online credits start, whenever that start arrives."""

    @pytest.mark.parametrize(
        ("basis", "online_ms", "due"),
        [
            # Read before an online start was known (or before this build): read again at it.
            ("steps back to the earliest kept start", 1_346_000, True),
            ("steps back to the earliest kept start; online credits start at 1346000 ms", 1_346_000, False),
            # The online start moved: read at the new one.
            ("steps back to the earliest kept start; online credits start at 1346000 ms", 1_380_000, True),
            ("steps back to the earliest kept start", None, False),
            # The online start went away: nothing new to read at.
            ("steps back to the earliest kept start; online credits start at 1346000 ms", None, False),
            (None, 1_346_000, True),  # stored before the look-back, with an online start
        ],
        ids=["not-read-at-it", "read-at-it", "moved", "no-online-start", "online-start-gone", "pre-look-back"],
    )
    def test_nothing_found(self, ctx, basis, online_ms, due) -> None:
        rec = _episode(ctx)
        if online_ms is not None:
            _online(ctx, rec, Source.INTRODB, online_ms)
        _nothing_found(ctx, rec, basis)
        assert detector.credits_text_due(rec, ctx) is due

    def test_both_clocks_are_one_basis(self, ctx) -> None:
        rec = _episode(ctx)
        _online(ctx, rec, Source.INTRODB, 1_346_000)
        ctx.store.set_frame_rate(rec.id, 25.0, identity=(100, 1))
        _nothing_found(ctx, rec, "steps back to the earliest kept start; online credits start at 1346000 ms")
        # Read at the raw start only (before the rate was probed): the file's own clock is still to read.
        assert detector.credits_text_due(rec, ctx) is True
        _nothing_found(
            ctx, rec, "steps back to the earliest kept start; online credits start at 1346000 ms, 1290869 ms"
        )
        assert detector.credits_text_due(rec, ctx) is False

    def test_a_found_start_is_not_read_again_for_an_online_start(self, ctx) -> None:
        rec = _episode(ctx)
        _online(ctx, rec, Source.INTRODB, 1_346_000)
        ctx.store.replace_detector_answer(
            rec.id,
            {Source.CREDITS_TEXT: [Candidate(MarkerType.CREDITS, 1_300_000, None, Source.CREDITS_TEXT)]},
            version=detector.CREDITS_TEXT_VERSION,
            run=(Source.CREDITS_TEXT, detector.LOOK_BACK_BASIS),
        )
        assert detector.credits_text_due(rec, ctx) is False


class TestDetect:
    def _detect(self, monkeypatch, ctx, rec, start_s: float | None) -> tuple[DetectorAnswer, list[dict]]:
        seen: list[dict] = []

        def find_credits(path, **kwargs):
            seen.append(kwargs)
            return answer(start_s)

        monkeypatch.setattr(detector, "get_textdet_pool", lambda: SimpleNamespace())
        monkeypatch.setattr(detector, "find_credits", find_credits)
        return detector.detect_credits_text(rec, ctx=ctx), seen

    def test_nothing_found_is_stored_with_the_online_start_it_was_read_at(self, monkeypatch, ctx) -> None:
        rec = _episode(ctx)
        _online(ctx, rec, Source.SKIPDB, 1_346_000)
        result, (call,) = self._detect(monkeypatch, ctx, rec, None)
        assert call["online_starts_s"] == [1346.0]
        assert result == DetectorAnswer((), "steps back to the earliest kept start; online credits start at 1346000 ms")
        # Stored that way, the file isn't read again for the same start.
        ctx.store.replace_detector_answer(
            rec.id, {Source.CREDITS_TEXT: []}, version=detector.CREDITS_TEXT_VERSION,
            run=(Source.CREDITS_TEXT, result.signature),
        )  # fmt: skip
        assert detector.credits_text_due(rec, ctx) is False

    def test_without_an_online_start_nothing_changes(self, monkeypatch, ctx) -> None:
        rec = _episode(ctx)
        result, (call,) = self._detect(monkeypatch, ctx, rec, None)
        assert "online_starts_s" not in call
        assert result == DetectorAnswer((), detector.LOOK_BACK_BASIS)

    def test_a_found_start_keeps_its_usual_basis(self, monkeypatch, ctx) -> None:
        rec = _episode(ctx)
        _online(ctx, rec, Source.INTRODB, 1_346_000)
        result, _ = self._detect(monkeypatch, ctx, rec, 1351.0)
        assert result == DetectorAnswer(
            (Candidate(MarkerType.CREDITS, 1_351_000, None, Source.CREDITS_TEXT, credit_roll=True),),
            detector.LOOK_BACK_BASIS,
        )


def test_a_node_is_sent_the_online_start(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[dict] = []

    def run(_op, _path, params, **_kwargs):
        sent.append(params)
        return {"result": {"start_s": None, "end_s": None, "key_rows": [], "fine_rows": [], "end_rows": []}}

    monkeypatch.setattr(remote_ops, "run_on_node", run)
    args = dict(duration_ms=DURATION_MS, is_episode=True, ffmpeg="ffmpeg", gpu=None, gpu_device_path=None)
    starts = (ONLINE_S, 1290.868)
    assert remote_ops.find_credits("/video/S01E01.mkv", online_starts_s=starts, **args).start_s is None
    assert sent[-1]["online_starts_s"] == [ONLINE_S, 1290.868]
    assert remote_ops.find_credits("/video/S01E01.mkv", **args).start_s is None
    assert "online_starts_s" not in sent[-1]


class TestRuleJAtTwoFramesASecond:
    """The real reading of the window (``_read_credits``) on frames made up per decode window."""

    @staticmethod
    def _read(monkeypatch, frame_at, window_end_s: float = ONLINE_S + 80.0) -> detector.CreditsTextResult:
        def decode_rows(path, *, start_s, length_s, fps, keyframes_only, **_kwargs):
            end_s = DURATION_MS / 1000.0 if length_s is None else start_s + length_s
            step = 1.0 / fps
            return [frame_at(start_s + i * step) for i in range(int(round((end_s - start_s) / step)))]

        monkeypatch.setattr(frames, "decode_rows", decode_rows)
        return detector._read_credits(
            "/video/S01E01.mkv", duration_ms=DURATION_MS, tail_start=ONLINE_S - 45.0,
            decode={"cancel_check": None, "pause_check": Freeze.of(None)}, thinning=frames.KeyframeThinning(),
            earliest_start_s=ONLINE_S - 10.0, show=lambda _t: None, scale=1, seen=(), decoded=None,
            sample_fps=2, window_end_s=window_end_s,
        )  # fmt: skip

    def test_a_roll_running_past_the_window_has_no_end(self, monkeypatch) -> None:
        found = self._read(monkeypatch, lambda t: dark(t, 4) if t >= ONLINE_S else bright(t))
        assert found.start_s == pytest.approx(ONLINE_S, abs=1.0)
        # The window stops 80 s in; the roll may run on to the end of the file, so no end is made up at its edge.
        assert found.end_s is None

    def test_a_scene_read_after_the_roll_inside_the_window_gives_an_end(self, monkeypatch) -> None:
        found = self._read(monkeypatch, lambda t: dark(t, 4) if ONLINE_S <= t < ONLINE_S + 30 else bright(t))
        assert found.start_s == pytest.approx(ONLINE_S, abs=1.0)
        assert found.end_s == pytest.approx(ONLINE_S + 30, abs=2.0)

    def test_story_captions_near_the_online_start_are_no_roll(self, monkeypatch) -> None:
        # Burnt-in captions all through the story and past the online start: text on screen everywhere, no roll.
        found = self._read(monkeypatch, lambda t: caption(t, 3 if int(t) % 3 == 0 else 1, int(t)))
        assert found.start_s is None


@pytest.mark.parametrize(("after_end", "readings"), [(True, [1, 2]), (False, [1])])
def test_the_roll_reads_after_an_answers_end_only_when_asked(after_end: bool, readings: list[int]) -> None:
    scales: list[int] = []

    def read(*, scale, seen, decoded, **_after):
        scales.append(scale)
        return detector.CreditsTextResult(1351.0 if scale == 1 else None, 1380.0, ((1300.0, 0, 120.0, ()),), (), ())

    found = detector._the_roll("/video/S01E01.mkv", read, after_end=after_end)
    assert scales == readings
    assert (found.start_s, found.end_s) == (1351.0, 1380.0)


@pytest.mark.parametrize(
    ("frame_rate", "reason"),
    [
        (25.0, "sources agree: credits_text, introdb; start from credit text"),
        (29.97, "single source (credits_text); sources disagree: credits_text, introdb/theintrodb"),
    ],
)
def test_a_roll_found_at_the_start_on_the_files_clock_agrees_with_the_online_answer(frame_rate, reason) -> None:
    # IntroDB timed a film-rate release; on this 25 fps file the credits come 4.1 % sooner, where the frames found them.
    from media_preview_generator.markers.decide import APP_PUBLISH_WHEN, DecisionContext, DecisionStatus, decide

    ctx = DecisionContext(
        DURATION_MS, False, APP_PUBLISH_WHEN, frozenset({MarkerType.CREDITS}),
        ("credits_text", "introdb"), credits_window_ms=0, credits_scan_window_ms=450_000, frame_rate=frame_rate,
    )  # fmt: skip
    evidence = [
        Candidate(MarkerType.CREDITS, 1_346_000, None, Source.INTRODB),
        Candidate(MarkerType.CREDITS, 1_291_000, None, Source.CREDITS_TEXT),
    ]
    decision = decide(evidence, ctx, {})[MarkerType.CREDITS]
    assert (decision.status, decision.markers[0].start_ms, decision.reason) == (
        DecisionStatus.DECIDED,
        1_291_000,
        reason,
    )
