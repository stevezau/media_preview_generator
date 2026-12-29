"""The credits reader's sections: stretches of text before and after the roll, split by scenes and kept when the words
on their cards prove them. Synthetic video: a function from a second to what the frame shows, behind a fake decode and
a fake card reader (no ffmpeg, no OCR)."""

from __future__ import annotations

import dataclasses
import math
from collections.abc import Callable
from functools import partial
from typing import Any
from unittest.mock import MagicMock

import pytest

from media_preview_generator.marker_types import Candidate, MarkerType, Source
from media_preview_generator.markers.credits import cards as cards_mod
from media_preview_generator.markers.credits import (
    credit_words,
    detector,
    detector_due,
    detector_reads,
    detector_rows,
    detector_scene,
    detector_sections,
    detector_server,
    roll_rule,
)
from media_preview_generator.markers.credits.detector_reads import CreditsTextResult, Section
from media_preview_generator.media.ffprobe import AudioStream, ProbeError
from media_preview_generator.subprocesses.freeze import Freeze
from tests.markers.credits import helpers
from tests.markers.credits.helpers import cards

DURATION_S = 1000.0
# A GPU decode of the video above, as these tests' file is handed to every decode.
decode_arguments = partial(
    helpers.decode_arguments, gpu="NVIDIA", gpu_device_path="cuda:0", ffmpeg_threads=4, duration_s=DURATION_S
)
# What a second shows: (boxes, luma). Dark 10, lit 120.
Frame = tuple[int, float]
Video = Callable[[float], Frame]
DARK_ROLE = ["Directed by", "Jane Doe"]
NAMES = ["Chris Evans", "Scarlett Johansson"]
MORE_NAMES = ["Anthony Mackie", "Sebastian Stan"]


def row(video: Video, t: float) -> roll_rule.Row:
    boxes, luma = video(t)
    return (float(t), boxes, luma, cards(boxes))


def keyframes(video: Video, start: float, end: float, every: float = 10.0) -> tuple[roll_rule.Row, ...]:
    out = []
    t = start
    while t < end:
        out.append(row(video, t))
        t += every
    return tuple(out)


class Fake:
    """A fake decode and card reader over a video, recording every call."""

    def __init__(self, video: Video, words: Callable[[float], list[str]]) -> None:
        self.video = video
        self.words = words
        self.decodes: list[dict[str, Any]] = []
        self.reads: list[float] = []
        self.read_limits: list[float] = []

    def decode_rows(self, path: str, **kwargs: Any) -> list[roll_rule.Row]:
        self.decodes.append(kwargs)
        step = 1.0 / kwargs["fps"]
        rows = []
        t = kwargs["start_s"]
        while t < kwargs["start_s"] + kwargs["length_s"]:
            rows.append(row(self.video, t))
            t += step
        return rows

    def read_text_at(self, path: str, *, at_s: float, **kwargs: Any) -> list[str]:
        self.reads.append(at_s)
        if "timeout_s" in kwargs:
            self.read_limits.append(kwargs["timeout_s"])
        return self.words(at_s)


def run(
    monkeypatch: pytest.MonkeyPatch,
    video: Video,
    words: Callable[[float], list[str]],
    *,
    roll_s: float,
    roll_end_s: float | None = None,
    tail_start_s: float = 400.0,
    earliest_start_s: float | None = None,
    prose_start_s: float | None = None,
    scale: int = 1,
    decode: dict[str, Any] | None = None,
    is_episode: bool = False,
) -> tuple[CreditsTextResult, Fake]:
    fake = Fake(video, words)
    monkeypatch.setattr(detector.frames, "decode_rows", fake.decode_rows)
    monkeypatch.setattr(detector.frames, "read_text_at", fake.read_text_at)
    found = CreditsTextResult(
        roll_s, roll_end_s, keyframes(video, tail_start_s, DURATION_S),
        tuple(row(video, t) for t in range(int(roll_s) - 20, int(roll_s) + 2)), (),
        prose_start_s=prose_start_s, scale=scale,
    )  # fmt: skip
    result = detector_sections.find_sections(
        "/media/Movie.mkv", found, decode=decode or decode_arguments(), read_text=lambda planes: [], show=lambda text: None,
        tail_start_s=tail_start_s, earliest_start_s=earliest_start_s, is_episode=is_episode,
    )  # fmt: skip
    return result, fake


def video_of(*parts: tuple[float, float, Frame]) -> Video:
    """A video from (from second, to second, frame) parts; anything else is lit footage without text."""

    def frame(t: float) -> Frame:
        for start, end, shown in parts:
            if start <= t < end:
                return shown
        return (0, 120.0)

    return frame


def spoken(*parts: tuple[float, float, list[str]]) -> Callable[[float], list[str]]:
    def lines(t: float) -> list[str]:
        for start, end, said in parts:
            if start <= t < end:
                return said
        return []

    return lines


class TestDenseRows:
    def test_reads_the_window_at_half_a_frame_a_second_at_320x180(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fake = Fake(video_of(), spoken())
        monkeypatch.setattr(detector.frames, "decode_rows", fake.decode_rows)

        rows = detector_rows.dense_rows("/media/Movie.mkv", 600.0, 640.0, decode_arguments())

        call = fake.decodes[0]
        assert (call["start_s"], call["length_s"], call["keyframes_only"]) == (600.0, 40.0, False)
        assert (call["fps"], call["scale"]) == (detector_rows.SECTION_FPS, 1)
        assert (call["gpu"], call["gpu_device_path"], call["ffmpeg_threads"]) == ("NVIDIA", "cuda:0", 4)
        assert [r[0] for r in rows] == [600.0 + 2 * i for i in range(20)]


class TestShortEndRun:
    """A roll from only a short run at the file's end is kept only where its words prove it."""

    @pytest.mark.parametrize(("said", "kept"), [(["NEXT TIME", "ON THE SHOW"], False), (DARK_ROLE, True)])
    def test_a_short_end_run_needs_credit_words(
        self, monkeypatch: pytest.MonkeyPatch, said: list[str], kept: bool
    ) -> None:
        monkeypatch.setattr(detector.roll_rule, "short_end_run_only", lambda rows, params=None: True)
        video = video_of((990, 1000, (3, 10.0)))

        result, _ = run(monkeypatch, video, spoken((990, 1000, said)), roll_s=990.0)

        assert (result.start_s is not None) is kept

    def test_a_short_end_run_the_time_limit_left_unread_is_kept(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(detector.roll_rule, "short_end_run_only", lambda rows, params=None: True)
        video = video_of((600, 680, (2, 10.0)), (990, 1000, (3, 10.0)))

        def words(at_s: float) -> list[str]:
            if at_s >= 990.0:
                raise detector.frames.DecodeTimeoutError("out of time")
            return DARK_ROLE if 600 <= at_s < 680 else []

        result, _ = run(monkeypatch, video, words, roll_s=990.0)

        assert [round(s.start_s / 10) for s in result.sections] == [60, 99]
        assert result.start_s == 990.0

    def test_a_long_roll_is_kept_whatever_it_reads(self, monkeypatch: pytest.MonkeyPatch) -> None:
        video = video_of((900, 1000, (3, 10.0)))

        result, _ = run(monkeypatch, video, spoken((900, 1000, ["NEXT TIME", "ON THE SHOW"])), roll_s=900.0)

        assert result.start_s is not None


class TestStoryTextTakenForTheRoll:
    """Signs in an episode's story can look like a roll; the frames' words tell."""

    SIGNS = ["KEEP CLEAR", "Members Only"]

    @pytest.fixture(autouse=True)
    def _untagged_audio(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._audio_in(monkeypatch, None)

    @staticmethod
    def _audio_in(monkeypatch: pytest.MonkeyPatch, *languages: str | None) -> None:
        streams = [AudioStream(i, "aac", 2, language) for i, language in enumerate(languages, start=1)]
        monkeypatch.setattr(detector_scene, "audio_streams", lambda path, **_: streams)

    def _run(self, monkeypatch, said, *, is_episode: bool = True, end_s: float = 800.0, **kwargs):
        video = video_of((700, end_s, (3, 10.0)), (980, 1000, (3, 10.0)))
        return run(monkeypatch, video, said, roll_s=700.0, roll_end_s=end_s, is_episode=is_episode, **kwargs)

    def test_signs_with_a_scene_after_them_are_no_credits(self, monkeypatch: pytest.MonkeyPatch) -> None:
        result, _ = self._run(monkeypatch, spoken((700, 800, self.SIGNS)))
        assert (result.start_s, result.end_s, result.sections) == (None, None, ())

    def test_the_credits_after_the_signs_stand_in_for_them(self, monkeypatch: pytest.MonkeyPatch) -> None:
        result, _ = self._run(monkeypatch, spoken((700, 800, self.SIGNS), (980, 1000, DARK_ROLE)))
        assert [section.start_s for section in result.sections] == [980.0]
        assert (result.start_s, result.end_s) == (980.0, None)

    def test_the_credits_before_the_signs_keep_their_own_end(self, monkeypatch: pytest.MonkeyPatch) -> None:
        video = video_of((600, 640, (3, 10.0)), (700, 800, (3, 10.0)))
        said = spoken((600, 640, DARK_ROLE), (700, 800, self.SIGNS))
        result, _ = run(monkeypatch, video, said, roll_s=700.0, roll_end_s=800.0, is_episode=True)
        assert result.start_s == 600.0 and result.end_s is not None and result.end_s < 650

    def test_credits_the_first_three_frames_miss_are_proven_by_more(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Power Book II: Ghost: a legal line and a logo on the frames read first, roles and names between them.
        said = spoken((700, 710, ["Filmed with Support"]), (740, 760, ["STUDIO ORIGINALS"]),
                      (790, 800, ["STUDIO ORIGINALS"]), (710, 740, DARK_ROLE), (760, 790, DARK_ROLE))  # fmt: skip
        result, fake = self._run(monkeypatch, said)
        assert result.start_s == 700.0 and "directed by" in result.sections[0].words
        assert len(fake.reads) <= detector_reads.SECTION_READS + detector_sections.SECTION_ROLL_READS

    @pytest.mark.parametrize("said", [[], ["TAP", "()"], ["ЖИCCEP", "PEXHCCEP"]])
    def test_credits_in_a_script_the_reader_cant_read_stay(self, monkeypatch, said: list[str]) -> None:
        result, _ = self._run(monkeypatch, spoken((700, 800, said)))
        assert result.start_s == 700.0

    @pytest.mark.parametrize("languages, kept", [
        (["eng"], False), (["eng", "fre"], False),
        (["rus"], True), (["eng", "jpn"], True), (["eng", None], True), (["und"], True), ([], True),
    ])  # fmt: skip
    @pytest.mark.parametrize("said", [[], ["299"], ["HK", "BRAGA", "Dafne"]])
    def test_text_that_proves_nothing_is_story_in_a_show_with_latin_letters(self, monkeypatch, said, languages, kept):
        # Hell's Kitchen: the names on its cooks' jackets. Its credits would be in letters the reader knows.
        self._audio_in(monkeypatch, *languages)
        result, _ = self._run(monkeypatch, spoken((700, 800, said)))
        assert (result.start_s is not None) is kept

    def test_a_cast_list_stays_in_a_show_with_latin_letters(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._audio_in(monkeypatch, "eng")
        names = [["Grace Park", "Marko Stone"], ["Will Okafor", "Ann Hunter"], ["John Petrov", "May Rivers"]]
        said = spoken(*((700 + 34 * i, 734 + 34 * i, lines) for i, lines in enumerate(names)))
        result, _ = self._run(monkeypatch, said)
        assert result.start_s == 700.0

    @pytest.mark.parametrize("language, said, kept", [("eng", [], False), ("rus", [], True), ("eng", DARK_ROLE, True)])
    def test_a_roll_no_stretch_holds_is_read_too(self, monkeypatch, language: str, said: list[str], kept: bool) -> None:
        # The Sylvester and Tweety Mysteries: the roll's own rows were dropped, and credits followed a scene later.
        self._audio_in(monkeypatch, language)
        video = video_of((900, 1000, (3, 10.0)))
        words = spoken((700, 800, said), (900, 1000, DARK_ROLE))
        result, _ = run(monkeypatch, video, words, roll_s=700.0, roll_end_s=800.0, is_episode=True)
        assert [section.start_s for section in result.sections] == ([700.0, 900.0] if kept else [900.0])
        assert result.sections[0].words == (("directed by", "Jane Doe") if said or not kept else ())

    @pytest.mark.parametrize("last, starts", [(["299"], [700.0]), (DARK_ROLE, [900.0])])
    def test_unproven_names_on_both_sides_of_a_scene_stay(self, monkeypatch, last: list[str], starts) -> None:
        # Credits to the file's end with a scene inside them, in letters the reader hardly reads.
        self._audio_in(monkeypatch, "eng")
        video = video_of((700, 800, (3, 10.0)), (900, 1000, (3, 10.0)))
        words = spoken((700, 800, ["299"]), (900, 1000, last))
        result, _ = run(monkeypatch, video, words, roll_s=700.0, is_episode=True)
        assert [section.start_s for section in result.sections] == starts

    def test_captions_with_job_titles_never_pull_the_start_back_over_the_story(self, monkeypatch) -> None:
        # Undercover Billionaire: two people's captions before the roll, which the normal reads miss.
        video = video_of((640, 800, (3, 10.0)))
        captions = spoken((650, 670, ["RJ MESSENGER", "Director of BBQ"]),
                          (685, 700, ["KATHI DANIELSON", "Producer, Erie Rib Fest"]))  # fmt: skip
        result, _ = run(monkeypatch, video, captions, roll_s=740.0, roll_end_s=800.0, is_episode=True)
        assert result.start_s == 740.0
        assert "director" in result.sections[0].words

    def test_an_audio_list_that_cant_be_read_keeps_the_credits(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def fail(path: str, **_: Any) -> list:
            raise ProbeError("no ffprobe")

        monkeypatch.setattr(detector_scene, "audio_streams", fail)
        result, _ = self._run(monkeypatch, spoken())
        assert result.start_s == 700.0

    def test_proven_credits_never_ask_for_the_language(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(detector_scene, "audio_streams", lambda path, **_: pytest.fail("asked"))
        result, _ = self._run(monkeypatch, spoken((700, 800, DARK_ROLE)))
        assert result.start_s == 700.0

    @pytest.mark.parametrize("signs_s, kept", [(40, True), (60, False)])
    def test_a_few_everyday_words_among_unread_credits_are_no_sign(self, monkeypatch, signs_s: int, kept: bool) -> None:
        # Black Clover: three song and studio names in English among a page of Japanese.
        result, _ = self._run(monkeypatch, spoken((700, 700 + signs_s, self.SIGNS)))
        assert (result.start_s is not None) is kept

    @pytest.mark.parametrize(("cards_shown", "kept"), [
        ([["Young Woman", "Grace Nguyen"], ["Store Clerk", "Will Okafor"], ["Old Man", "John Petrov"]], True),
        ([["Grace Park", "Marko Stone"], ["Will Okafor", "Ann Hunter"], ["John Petrov", "May Rivers"]], True),
        ([["Grace Nguyen", "Local Baker"]] * 3, False),
        ([["Members Only", "Keep Clear"], ["Fresh Bread", "Two Dollars"], ["No Parking", "Main Street"]], False),
    ], ids=["characters-and-actors", "names-alone", "one-caption", "signs"])  # fmt: skip
    def test_a_cast_list_without_a_role_stays(self, monkeypatch, cards_shown: list[list[str]], kept: bool) -> None:
        said = spoken(*((700 + 34 * i, 734 + 34 * i, lines) for i, lines in enumerate(cards_shown)))
        result, _ = self._run(monkeypatch, said)
        assert (result.start_s is not None) is kept

    @pytest.mark.parametrize("said, kept", [([], False), (["TAP", "()"], True), (["ЖИCCEP", "PEXHCCEP"], True)])
    def test_text_nobody_can_read_goes_when_proven_credits_follow(self, monkeypatch, said, kept: bool) -> None:
        # Sleepy Hollow: candle light taken for text, a minute before the credits.
        result, _ = self._run(monkeypatch, spoken((700, 800, said), (980, 1000, DARK_ROLE)))
        assert [section.start_s for section in result.sections] == ([700.0, 980.0] if kept else [980.0])
        assert result.start_s == (700.0 if kept else 980.0)

    def test_proven_credits_before_unread_ones_leave_them(self, monkeypatch: pytest.MonkeyPatch) -> None:
        video = video_of((600, 640, (3, 10.0)), (700, 800, (3, 10.0)))
        result, _ = run(monkeypatch, video, spoken((600, 640, DARK_ROLE)), roll_s=700.0, roll_end_s=800.0,
                        is_episode=True)  # fmt: skip
        assert result.start_s == 700.0 and len(result.sections) == 2

    def test_a_title_in_english_beside_japanese_is_no_sign(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Dragon Ball Super: its logo reads "SUPER" over the Japanese title.
        result, _ = self._run(monkeypatch, spoken((700, 800, ["SUPER", "ドラゴンボール"]), (980, 1000, DARK_ROLE)))
        assert result.start_s == 700.0

    def test_a_section_says_its_credits_are_in_japanese(self, monkeypatch: pytest.MonkeyPatch) -> None:
        result, _ = self._run(monkeypatch, spoken((700, 800, ["CAST", "Yuji Itadori", "榎木淳也"])), end_s=1000.0)
        assert "榎木淳也" in result.sections[0].words

    def test_signs_are_read_apart_from_the_names_over_the_last_scene(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Brooklyn Nine-Nine: a printed shirt all through the last act, then names over its last scene, in one stretch.
        said = spoken((700, 800, self.SIGNS), (802, 1000, ["Dr. Goor", "ARTS"]))
        video = video_of((700, 1000, (3, 10.0)))
        result, _ = run(monkeypatch, video, said, roll_s=700.0, roll_end_s=800.0, is_episode=True)
        assert (result.start_s, result.sections) == (None, ())

    def test_an_ending_to_the_files_end_is_not_read_again(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # A studio's own card proves nothing either, and it is what a skip is for.
        result, fake = self._run(monkeypatch, spoken((700, 1000, self.SIGNS)), end_s=1000.0)
        assert result.start_s == 700.0 and len(fake.reads) == detector_reads.SECTION_READS

    def test_films_keep_their_roll(self, monkeypatch: pytest.MonkeyPatch) -> None:
        result, _ = self._run(monkeypatch, spoken((700, 800, self.SIGNS)), is_episode=False)
        assert result.start_s == 700.0


class TestDenseRowsCost:
    def test_the_dense_decode_skips_non_reference_frames_and_the_one_fps_decodes_do_not(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        video = video_of((600, 680, (2, 10.0)), (760, 1000, (3, 10.0)))
        words = spoken((600, 680, DARK_ROLE), (760, 1000, ["Cast"]))

        _, fake = run(monkeypatch, video, words, roll_s=760.0)

        dense = [d for d in fake.decodes if d["fps"] == detector_rows.SECTION_FPS]
        one_fps = [d for d in fake.decodes if d["fps"] == 1]
        assert len(dense) == 1 and one_fps
        assert dense[0]["skip_non_ref"] is True
        assert all(not d.get("skip_non_ref", False) for d in one_fps)

    def test_the_dense_window_reaches_back_at_most_section_dense_max_s_from_the_roll(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        video = video_of((100, 160, (2, 10.0)), (900, 1000, (3, 10.0)))

        _, fake = run(monkeypatch, video, spoken((900, 1000, ["Cast"])), roll_s=900.0, tail_start_s=0.0)

        dense = next(d for d in fake.decodes if d["fps"] == detector_rows.SECTION_FPS)
        assert dense["start_s"] == 900.0 - detector_sections.SECTION_DENSE_MAX_S
        assert dense["start_s"] + dense["length_s"] == 900.0

    def test_a_window_shorter_than_one_frame_decodes_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fake = Fake(video_of(), spoken())
        monkeypatch.setattr(detector.frames, "decode_rows", fake.decode_rows)

        assert detector_rows.dense_rows("/media/Movie.mkv", 700.0, 701.9, decode_arguments()) == ()
        assert fake.decodes == []

    @pytest.mark.parametrize("scale", [1, 2])
    def test_every_section_decode_is_at_the_scale_the_answer_was_read_at(
        self, monkeypatch: pytest.MonkeyPatch, scale: int
    ) -> None:
        video = video_of((600, 680, (2, 10.0)), (760, 1000, (3, 10.0)))
        words = spoken((600, 680, DARK_ROLE), (760, 1000, ["Cast"]))

        _, fake = run(monkeypatch, video, words, roll_s=760.0, scale=scale)

        assert {d["fps"] for d in fake.decodes} == {detector_rows.SECTION_FPS, 1}
        assert {d["scale"] for d in fake.decodes} == {scale}

    def test_the_dense_decode_gets_the_callers_cancel_and_pause_objects(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fake = Fake(video_of(), spoken())
        monkeypatch.setattr(detector.frames, "decode_rows", fake.decode_rows)
        cancel, pause = (lambda: False), (lambda: False)
        decode = {**decode_arguments(), "cancel_check": cancel, "pause_check": pause}

        detector_rows.dense_rows("/media/Movie.mkv", 600.0, 640.0, decode)

        assert fake.decodes[0]["cancel_check"] is cancel
        assert fake.decodes[0]["pause_check"] is pause

    def test_only_the_stretches_nearest_the_roll_are_read(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Eight stretches 30 s long, 30 s of scene between: the roll is the last.
        stretches = [(100.0 + 60 * k, 130.0 + 60 * k, (2, 10.0)) for k in range(8)]
        video = video_of(*stretches)
        words = spoken(*((a, b, DARK_ROLE) for a, b, _ in stretches))

        result, fake = run(monkeypatch, video, words, roll_s=520.0, tail_start_s=0.0)

        assert len(result.sections) == detector_sections.SECTION_MAX_STRETCHES
        assert result.sections[0].start_s >= 100.0 + 60 * 2 - 2.0
        assert all(at >= 220.0 for at in fake.reads)


class TestSectionsDeadline:
    class _Clock(Freeze):
        """A Freeze whose clock jumps ``step_s`` on every look."""

        def __init__(self, step_s: float) -> None:
            super().__init__()
            self.now = 0.0
            self.step_s = step_s

        def clock(self) -> float:
            self.now += self.step_s
            return self.now

    def test_every_decode_and_read_gets_what_is_left_of_one_deadline(self, monkeypatch: pytest.MonkeyPatch) -> None:
        video = video_of((600, 680, (2, 10.0)), (760, 1000, (3, 10.0)))
        words = spoken((600, 680, DARK_ROLE), (760, 1000, ["Cast"]))
        clock = self._Clock(step_s=1.0)

        _, fake = run(monkeypatch, video, words, roll_s=760.0, decode={**decode_arguments(), "pause_check": clock})

        limits = [d["timeout_s"] for d in fake.decodes]
        assert all(0 < limit < detector_sections.SECTIONS_TIMEOUT_S for limit in limits)
        assert limits == sorted(limits, reverse=True)
        assert fake.read_limits and all(0 < limit < detector_sections.SECTIONS_TIMEOUT_S for limit in fake.read_limits)

    def test_a_deadline_that_ran_out_is_a_decode_timeout(self, monkeypatch: pytest.MonkeyPatch) -> None:
        video = video_of((600, 680, (2, 10.0)), (760, 1000, (3, 10.0)))
        words = spoken((600, 680, DARK_ROLE), (760, 1000, ["Cast"]))
        clock = self._Clock(step_s=detector_sections.SECTIONS_TIMEOUT_S)

        with pytest.raises(detector.frames.DecodeTimeoutError):
            run(monkeypatch, video, words, roll_s=760.0, decode={**decode_arguments(), "pause_check": clock})

    def test_the_sections_proven_before_the_time_ran_out_are_kept(self, monkeypatch: pytest.MonkeyPatch) -> None:
        video = video_of((500, 560, (2, 10.0)), (700, 760, (2, 10.0)), (860, 1000, (3, 10.0)))
        words = spoken((500, 560, DARK_ROLE), (700, 760, DARK_ROLE), (860, 1000, ["Cast"]))

        def read(path: str, *, at_s: float, **kwargs: Any) -> list[str]:
            if 700 <= at_s < 760:
                raise detector.frames.DecodeTimeoutError("out of time")
            return words(at_s)

        monkeypatch.setattr(Fake, "read_text_at", lambda self, path, **kwargs: read(path, **kwargs))

        result, _ = run(monkeypatch, video, words, roll_s=860.0)

        assert [round(s.start_s / 100) for s in result.sections] == [5, 9]
        assert (result.start_s, result.end_s) == (860.0, None)


class TestWhatProvesASection:
    """A stretch that doesn't hold the roll needs more than a role word or two names (lower thirds hold both)."""

    def _sections_before_a_roll(self, monkeypatch: pytest.MonkeyPatch, lines: list[str]) -> list[Section]:
        video = video_of((600, 680, (2, 10.0)), (760, 1000, (3, 10.0)))
        words = spoken((600, 680, lines), (760, 1000, ["Cast", "Chris Evans"]))
        result, _ = run(monkeypatch, video, words, roll_s=760.0)
        return list(result.sections)

    @pytest.mark.parametrize(
        "lines",
        [["JOHN BRENNAN", "Former CIA Director"], ["LIVE", "Camera 2"], ["Directed by"]],
        ids=["lower-third", "live-camera", "role-alone"],
    )
    def test_a_lone_card_that_isnt_a_credit_proves_nothing(
        self, monkeypatch: pytest.MonkeyPatch, lines: list[str]
    ) -> None:
        assert [s.start_s for s in self._sections_before_a_roll(monkeypatch, lines)] == [760.0]

    def test_two_different_credit_cards_prove_a_section(self, monkeypatch: pytest.MonkeyPatch) -> None:
        video = video_of((600, 680, (2, 10.0)), (760, 1000, (3, 10.0)))
        words = spoken((600, 640, ["Cast"]), (640, 680, ["Costume Designer"]), (760, 1000, ["Cast", "Chris Evans"]))

        result, _ = run(monkeypatch, video, words, roll_s=760.0)

        assert 598.0 <= result.sections[0].start_s <= 600.0
        assert len(result.sections) == 2

    def test_one_card_read_three_times_is_one_card(self, monkeypatch: pytest.MonkeyPatch) -> None:
        video = video_of((600, 680, (2, 10.0)), (760, 1000, (3, 10.0)))
        words = spoken((600, 680, ["Cast"]), (760, 1000, ["Cast", "Chris Evans"]))

        result, _ = run(monkeypatch, video, words, roll_s=760.0)

        assert [s.start_s for s in result.sections] == [760.0]


class TestSections:
    def test_mid_credits_scene_splits_two_sections(self, monkeypatch: pytest.MonkeyPatch) -> None:
        video = video_of((600, 680, (2, 10.0)), (760, 1000, (3, 10.0)))
        words = spoken((600, 680, DARK_ROLE), (760, 1000, ["Cast", "Chris Evans"]))

        result, _ = run(monkeypatch, video, words, roll_s=760.0)

        first, second = result.sections
        assert 598.0 <= first.start_s <= 600.0
        assert 679.0 <= first.end_s <= 680.0
        assert first.words[0] == "directed by"
        assert (second.start_s, second.end_s) == (760.0, None)
        assert (result.start_s, result.end_s) == (760.0, None)

    def test_credits_too_faint_for_the_decode_between_two_sections_join_them(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A roll beside bloopers: the 320x180 decode boxes nothing from 680 s to 760 s, the larger read sees the names.
        video = video_of((600, 680, (2, 10.0)), (760, 1000, (3, 10.0)))
        words = spoken(
            (600, 680, DARK_ROLE), (680, 760, ["Second Unit", "Jane Doe", "John Roe"]), (760, 1000, ["Cast"])
        )

        result, fake = run(monkeypatch, video, words, roll_s=760.0)

        [section] = result.sections
        assert 598.0 <= section.start_s <= 600.0
        assert section.end_s is None
        gap_reads = [at for at in fake.reads if 680 < at < 760]
        assert len(gap_reads) == 7
        assert (
            max(b - a for a, b in zip([680.0, *gap_reads], [*gap_reads, 760.0], strict=True))
            < detector_sections.BRIDGE_STEP_S
        )

    def test_a_scene_inside_a_gap_of_credits_keeps_the_sections_apart(self, monkeypatch: pytest.MonkeyPatch) -> None:
        video = video_of((600, 680, (2, 10.0)), (760, 1000, (3, 10.0)))
        words = spoken((600, 680, DARK_ROLE), (680, 710, ["Second Unit", "Jane Doe"]), (722, 760, ["Second Unit", "Jane Doe"]),
                       (760, 1000, ["Cast"]))  # fmt: skip

        result, _ = run(monkeypatch, video, words, roll_s=760.0)

        assert len(result.sections) == 2

    def test_story_text_between_two_sections_keeps_them_apart(self, monkeypatch: pytest.MonkeyPatch) -> None:
        video = video_of((600, 680, (2, 10.0)), (760, 1000, (3, 10.0)))
        words = spoken((600, 680, DARK_ROLE), (680, 760, ["OPEN 24 HOURS"]), (760, 1000, ["Cast"]))

        result, _ = run(monkeypatch, video, words, roll_s=760.0)

        assert len(result.sections) == 2

    def test_the_roll_keeps_its_end_and_a_section_after_it_is_found(self, monkeypatch: pytest.MonkeyPatch) -> None:
        video = video_of((700, 760, (3, 10.0)), (860, 940, (2, 10.0)))
        words = spoken((700, 760, ["Cast", "Chris Evans"]), (860, 940, DARK_ROLE))

        result, _ = run(monkeypatch, video, words, roll_s=700.0, roll_end_s=760.0)

        assert [(s.start_s, s.end_s) for s in result.sections][0] == (700.0, 760.0)
        assert 858.0 <= result.sections[1].start_s <= 860.0
        assert (result.start_s, result.end_s) == (700.0, 760.0)

    def test_a_dark_card_before_credits_over_the_picture_keeps_the_section(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The stretch opens on a dark card and goes on as one-line credits over the picture: only the dark card counts
        # as a credit frame, so the refined end lands before the section's own start.
        video = video_of((600, 602, (1, 10.0)), (602, 660, (1, 120.0)), (760, 1000, (3, 10.0)))
        words = spoken((602, 660, DARK_ROLE), (760, 1000, ["Cast"]))

        result, _ = run(monkeypatch, video, words, roll_s=760.0)

        first, second = result.sections
        assert 601.0 <= first.start_s <= 650.0
        assert first.end_s is not None and first.end_s >= 650.0
        assert second.start_s == 760.0

    def test_story_stretch_without_credit_words_is_dropped(self, monkeypatch: pytest.MonkeyPatch) -> None:
        video = video_of((500, 530, (1, 120.0)), (760, 1000, (3, 10.0)))
        words = spoken((500, 530, ["Wednesday", "UNIDENTIFIED AERIAL PHENOMENA (UAP)"]), (760, 1000, ["Cast"]))

        result, fake = run(monkeypatch, video, words, roll_s=760.0)

        assert [(s.start_s, s.end_s) for s in result.sections] == [(760.0, None)]
        assert any(500 <= at < 530 for at in fake.reads)

    def test_name_cards_alone_away_from_the_roll_are_not_a_section(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Signs, tickers and scoreboards read as names ("BOOSTERS SELL STOLEN SKIN"), so names alone prove nothing.
        video = video_of((600, 660, (2, 120.0)), (760, 1000, (3, 10.0)))
        words = spoken((600, 630, NAMES), (630, 660, MORE_NAMES), (760, 1000, ["Cast"]))

        result, _ = run(monkeypatch, video, words, roll_s=760.0)

        assert [(s.start_s, s.end_s) for s in result.sections] == [(760.0, None)]

    def test_two_billing_cards_naming_different_people_make_a_section(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # A film's own billing before its roll holds no role: "CHRIS PRATT", then "COLUMBIA PICTURES" "PRESENTS".
        video = video_of((600, 660, (2, 120.0)), (760, 1000, (3, 10.0)))
        words = spoken(
            (600, 630, ["CHRIS PRATT"]), (630, 660, ["COLUMBIA PICTURES", "PRESENTS"]), (760, 1000, ["Cast"])
        )

        result, _ = run(monkeypatch, video, words, roll_s=760.0)

        assert [s.start_s for s in result.sections] == [600.0, 760.0]

    @pytest.mark.parametrize(
        ("first", "second"),
        [
            (["POLICE PHOTO"], ["NEWS FOOTAGE"]),
            (["AND PEELE"], ["KEYAND PEELE"]),
            (["LAS VEGAS", "NEVADA"], ["MAVERICK MCNEALY", "U.S. RYDER CUP RANK #10"]),
        ],
        ids=["everyday-words", "one-title-read-twice", "lower-third-caption"],
    )
    def test_capitals_that_bill_nobody_new_prove_nothing(
        self, monkeypatch: pytest.MonkeyPatch, first: list[str], second: list[str]
    ) -> None:
        video = video_of((600, 660, (2, 120.0)), (760, 1000, (3, 10.0)))
        words = spoken((600, 630, first), (630, 660, second), (760, 1000, ["Cast"]))

        result, _ = run(monkeypatch, video, words, roll_s=760.0)

        assert [s.start_s for s in result.sections] == [760.0]

    def test_dark_textless_frames_never_split(self, monkeypatch: pytest.MonkeyPatch) -> None:
        video = video_of((600, 620, (2, 10.0)), (620, 700, (0, 5.0)), (700, 1000, (3, 10.0)))
        words = spoken((600, 620, DARK_ROLE), (700, 1000, ["Cast"]))

        result, _ = run(monkeypatch, video, words, roll_s=700.0)

        assert len(result.sections) == 1
        assert 598.0 <= result.sections[0].start_s <= 600.0

    def test_section_holding_the_roll_keeps_its_start(self, monkeypatch: pytest.MonkeyPatch) -> None:
        video = video_of((640, 700, (1, 10.0)), (700, 1000, (3, 10.0)))
        words = spoken((640, 700, ["THE END"]), (700, 1000, ["Cast", "Chris Evans"]))

        result, _ = run(monkeypatch, video, words, roll_s=700.0)

        assert [(s.start_s, s.end_s) for s in result.sections] == [(700.0, None)]
        assert result.start_s == 700.0

    def test_the_roll_moves_to_an_earlier_credit_card_of_its_stretch(self, monkeypatch: pytest.MonkeyPatch) -> None:
        video = video_of((640, 700, (2, 10.0)), (700, 1000, (3, 10.0)))
        words = spoken((640, 700, DARK_ROLE), (700, 1000, ["Cast"]))

        result, _ = run(monkeypatch, video, words, roll_s=700.0)

        assert 638.0 <= result.start_s <= 640.0
        assert result.sections[0].start_s == result.start_s

    def test_the_rolls_own_first_card_never_moves_it_back_over_an_epilogue(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # An epilogue card right before the credits: the start walks back to the first credit card and no further.
        video = video_of((690, 697, (2, 10.0)), (697, 709, (3, 10.0)))
        words = spoken((690, 697, ["Among the 50 are Jimmy Burke and Paul Vario", "Both die in prison"]),
                       (697, 709, ["Post Production Supervisor", "Sarah Packham"]))  # fmt: skip

        result, fake = run(monkeypatch, video, words, roll_s=707.0)

        assert any(697 <= at < 707 for at in fake.reads), fake.reads
        assert 697.0 <= result.start_s <= 699.0

    def test_a_sign_of_two_name_lines_never_moves_the_roll_back(self, monkeypatch: pytest.MonkeyPatch) -> None:
        video = video_of((680, 700, (2, 120.0)), (700, 1000, (3, 10.0)))
        words = spoken((680, 700, ["ADVENT CALENDARS", "PREVIOUSLY USED"]),
                       (700, 1000, ["Executive Producer", "AL JEAN"]))  # fmt: skip

        result, fake = run(monkeypatch, video, words, roll_s=702.0)

        assert any(680 <= at < 700 for at in fake.reads)
        assert result.start_s == 702.0

    def test_the_rolls_own_first_card_keeps_the_rolls_start(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Text just before the roll's first card that reads as nothing: the walk back would step over it.
        video = video_of((690, 696, (3, 10.0)), (696, 712, (3, 10.0)))
        words = spoken((696, 712, ["Executive Producer", "AL JEAN"]))

        result, fake = run(monkeypatch, video, words, roll_s=701.0)

        assert any(696 <= at < 701 for at in fake.reads), fake.reads
        assert result.start_s == 701.0

    def test_a_start_moved_past_prose_never_moves_back_over_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        video = video_of((640, 1000, (2, 10.0)))
        words = spoken((640, 700, DARK_ROLE), (700, 1000, ["Cast"]))

        result, _ = run(monkeypatch, video, words, roll_s=700.0, prose_start_s=660.0)

        assert result.start_s == 700.0

    def test_a_roll_no_word_proves_is_kept_whole(self, monkeypatch: pytest.MonkeyPatch) -> None:
        video = video_of((760, 1000, (3, 10.0)))

        result, _ = run(monkeypatch, video, spoken(), roll_s=760.0)

        assert result.sections == (Section(760.0, None, ()),)

    def test_a_scene_after_the_roll_ends_it_only_where_a_later_section_is_proven(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A title card, a scene, then credits in a script the words don't cover: the roll still runs to the end.
        video = video_of((760, 770, (3, 10.0)), (800, 1000, (3, 10.0)))

        result, _ = run(monkeypatch, video, spoken(), roll_s=760.0)

        assert result.sections == (Section(760.0, None, ()),)
        assert (result.start_s, result.end_s) == (760.0, None)

    def test_nothing_before_the_earliest_start_is_read(self, monkeypatch: pytest.MonkeyPatch) -> None:
        video = video_of((450, 500, (2, 10.0)), (760, 1000, (3, 10.0)))
        words = spoken((450, 500, DARK_ROLE), (760, 1000, ["Cast"]))

        result, fake = run(monkeypatch, video, words, roll_s=760.0, earliest_start_s=600.0)

        assert len(result.sections) == 1
        assert fake.decodes[0]["start_s"] >= 600.0
        assert all(at >= 600.0 for at in fake.reads)

    def test_reads_stop_once_a_stretch_is_proven(self, monkeypatch: pytest.MonkeyPatch) -> None:
        video = video_of((600, 680, (2, 10.0)), (760, 1000, (3, 10.0)))
        words = spoken((600, 680, DARK_ROLE), (760, 1000, ["Cast"]))

        _, fake = run(monkeypatch, video, words, roll_s=760.0)

        assert len([at for at in fake.reads if 600 <= at < 680]) == 1


class TestAFrameTheGpuGivesNoneFor:
    """A GPU decode that exits cleanly without the frame a read asked for: the CPU is asked for that frame, so the end
    of the picture reads as it does there and a frame the GPU missed is still read."""

    @staticmethod
    def _find(
        monkeypatch: pytest.MonkeyPatch, none_at: Callable[[float], bool], on_cpu: list[str]
    ) -> tuple[CreditsTextResult, list[tuple[float, str | None, str | None]]]:
        asked: list[tuple[float, str | None, str | None]] = []

        def read_text_at(
            path: str, *, at_s: float, gpu: str | None, gpu_device_path: str | None, **_: Any
        ) -> list[str]:
            if not none_at(at_s):
                return NAMES  # names alone prove nothing, so the reads go on to the last frame
            asked.append((at_s, gpu, gpu_device_path))
            if gpu is not None:
                raise detector.frames.GpuReadNothingError("no frame")
            return on_cpu

        video = video_of((800, 1000, (12, 10.0)))
        monkeypatch.setattr(detector.frames, "decode_rows", Fake(video, spoken()).decode_rows)
        monkeypatch.setattr(detector.frames, "read_text_at", read_text_at)
        found = CreditsTextResult(800.0, None, keyframes(video, 400.0, DURATION_S), (), ())
        result = detector_sections.find_sections(
            "/media/Movie.mkv", found, decode=decode_arguments(), read_text=lambda planes: [], show=lambda text: None,
            tail_start_s=400.0, earliest_start_s=None,
        )  # fmt: skip
        return result, asked

    def test_only_that_frame_is_read_on_the_cpu(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _, asked = self._find(monkeypatch, lambda t: t >= 990.0, on_cpu=[])

        assert asked == [(990.0, "NVIDIA", "cuda:0"), (990.0, None, None)]

    def test_what_the_cpu_reads_there_counts(self, monkeypatch: pytest.MonkeyPatch) -> None:
        missed, _ = self._find(monkeypatch, lambda t: t >= 990.0, on_cpu=DARK_ROLE)
        blank, _ = self._find(monkeypatch, lambda t: t >= 990.0, on_cpu=[])

        assert ["directed by" in s.words for s in missed.sections] == [True]
        assert ["directed by" in s.words for s in blank.sections] == [False]


class TestCandidates:
    def _result(self, *sections: Section) -> CreditsTextResult:
        first = sections[-1]
        return CreditsTextResult(first.start_s, first.end_s, (), (), (), sections=sections)

    def test_one_candidate_per_section_with_the_words_as_origin(self) -> None:
        result = self._result(Section(600.0, 680.0, ("directed by", "cast")), Section(760.0, None, ("cast",)))

        found = detector_due.section_candidates(result, "")

        assert found == (
            Candidate(MarkerType.CREDITS, 600_000, 680_000, Source.CREDITS_TEXT, origin="directed by, cast"),
            Candidate(MarkerType.CREDITS, 760_000, None, Source.CREDITS_TEXT, origin="cast", credit_roll=True),
        )

    def test_the_chapter_label_goes_on_the_section_holding_the_roll_only(self) -> None:
        result = self._result(Section(600.0, 680.0, ("cast",)), Section(760.0, None, ("cast",)))

        found = detector_due.section_candidates(result, "the frames keep the credits chapter at 760000 ms")

        assert [c.origin for c in found] == ["cast", "the frames keep the credits chapter at 760000 ms"]

    def test_no_sections_gives_the_roll_alone(self) -> None:
        result = CreditsTextResult(760.0, None, (), (), ())

        found = detector_due.section_candidates(result, "")

        assert found == (
            Candidate(MarkerType.CREDITS, 760_000, None, Source.CREDITS_TEXT, origin="", credit_roll=True),
        )


@pytest.mark.parametrize(
    ("is_episode", "duration_min", "expected"),
    [
        (False, 120, 900.0),  # a tenth is 12 min: 15 min stays
        (False, 180, 1080.0),  # a tenth is 18 min, longer than 15
        (True, 22, 450.0),
        (True, 90, 540.0),  # a tenth is 9 min, longer than 7.5
    ],
)
def test_automatic_tail_is_at_least_a_tenth_of_the_file(is_episode: bool, duration_min: int, expected: float) -> None:
    assert detector.frames.tail_length_s(is_episode=is_episode, duration_ms=duration_min * 60_000) == expected


def test_a_chosen_window_ignores_the_files_length() -> None:
    assert detector.frames.tail_length_s(is_episode=False, duration_ms=180 * 60_000, movie_s=600) == 600.0


def test_a_server_part_joined_before_the_roll_moves_start_s_with_the_section() -> None:
    result = CreditsTextResult(760.0, None, (), (), (), sections=(Section(600.0, None, ("cast",)),))

    found = detector_due.section_candidates(result, "the frames keep the credits chapter at 600000 ms")

    assert [(c.credit_roll, c.origin) for c in found] == [(True, "the frames keep the credits chapter at 600000 ms")]


class TestServerSections:
    def _check(
        self,
        monkeypatch: pytest.MonkeyPatch,
        words: Callable[[float], list[str]],
        server: list[tuple[float, float | None]],
        *,
        roll: tuple[float, float | None] | None = (760.0, None),
        path: str = "/media/Movie.mkv",
        read: Callable[..., list[str]] | None = None,
        earliest_start_s: float | None = None,
        **options: Any,
    ) -> tuple[CreditsTextResult, Fake]:
        """Prove the servers' sections for an answer whose only section is ``roll`` (None: it found no roll).

        ``read`` stands in for the card reader; ``options`` go to ``_proven_server_sections`` as they are.
        """
        fake = Fake(video_of(), words)
        monkeypatch.setattr(detector.frames, "read_text_at", read or fake.read_text_at)
        start_s, end_s = roll or (None, None)
        sections = () if roll is None else (detector_reads.Section(start_s, end_s, ("cast",)),)
        found = CreditsTextResult(start_s, end_s, (), (), (), sections=sections)
        result = detector_server._proven_server_sections(
            path, found, server, decode=decode_arguments(), read_text=lambda planes: [], show=lambda text: None,
            earliest_start_s=earliest_start_s, **options,
        )  # fmt: skip
        return result, fake

    def test_a_server_section_its_words_prove_is_added_with_the_servers_end(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        result, _ = self._check(monkeypatch, spoken((600, 660, DARK_ROLE)), [(600.0, 660.0), (765.0, None)])

        assert [s.end_s for s in result.sections] == [660.0, None]
        assert 600.0 <= result.sections[0].start_s <= 601.5
        assert result.start_s == 760.0

    def test_a_section_starting_on_a_title_card_starts_at_its_first_credit(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        words = spoken((600, 621, ["the GOOD", "WIFE"]), (621, 660, DARK_ROLE))
        result, _ = self._check(monkeypatch, words, [(600.0, 660.0)])

        assert 621.0 <= result.sections[0].start_s <= 622.5

    def test_a_cast_list_going_on_after_a_fade_starts_at_its_first_card(self, monkeypatch: pytest.MonkeyPatch) -> None:
        cast = ["Russian Soldier", "JORG ELLMER", "Agent 47", "RUPERT FRIEND"]
        result, _ = self._check(monkeypatch, spoken((704, 760, cast)), [(630.0, 760.0)], roll=(640.0, 690.0))

        (_, cast_section) = result.sections
        assert 703.0 <= cast_section.start_s <= 706.0 and cast_section.end_s == 760.0

    def test_an_episode_edge_before_the_earliest_start_is_read_whole(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # A double episode: the first story's staff cards at 400 s, long before the file's earliest credits start.
        edges = [(380.0, 440.0)]
        result, _ = self._check(
            monkeypatch,
            spoken((400, 420, DARK_ROLE)),
            edges,
            path="/media/Show - S01E01-E02.mkv",
            earliest_start_s=600.0,
            edges_s=edges,
            kind=detector_reads.EPISODE_EDGE,
        )

        assert 399.0 <= result.sections[0].start_s <= 402.0
        assert 420.0 <= result.sections[0].end_s <= 425.0
        assert result.start_s == 760.0

    def test_a_long_edge_is_read_at_most_edge_max_reads_times(self, monkeypatch: pytest.MonkeyPatch) -> None:
        edges = [(300.0, 600.0)]
        _, fake = self._check(
            monkeypatch,
            spoken(),
            edges,
            path="/media/Show - S01E01-E02.mkv",
            earliest_start_s=700.0,
            edges_s=edges,
            kind=detector_reads.EPISODE_EDGE,
        )

        assert 0 < len(set(fake.reads)) <= detector_reads.EDGE_MAX_READS

    def test_an_edge_of_signs_read_as_cards_is_left_out(self, monkeypatch: pytest.MonkeyPatch) -> None:
        edges = [(380.0, 440.0)]
        result, _ = self._check(
            monkeypatch,
            spoken((380, 410, ["U.S. AIR FORCE"]), (410, 440, ["ICARUS BASE"])),
            edges,
            path="/media/Show - S01E01-E02.mkv",
            earliest_start_s=600.0,
            edges_s=edges,
            kind=detector_reads.EPISODE_EDGE,
        )

        assert [s.start_s for s in result.sections] == [760.0]

    def test_a_long_edge_is_read_every_edge_step_within_its_own_limit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Two 31-minute episodes: a 190 s edge needs about 95 reads, past the servers' sections' 60 s.
        edges = [(400.0, 590.0)]
        _, fake = self._check(
            monkeypatch,
            spoken(),
            edges,
            path="/media/Show - S01E01-E02.mkv",
            earliest_start_s=700.0,
            edges_s=edges,
            kind=detector_reads.EPISODE_EDGE,
            timeout_s=150.0,
        )

        picks = sorted(set(fake.reads))
        assert max(b - a for a, b in zip(picks, picks[1:], strict=False)) <= detector_reads.EDGE_STEP_S
        assert max(fake.read_limits) > detector_server.SERVER_SECTIONS_TIMEOUT_S

    def test_a_section_before_the_earliest_start_away_from_an_edge_is_cut(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        result, _ = self._check(monkeypatch, spoken((400, 420, DARK_ROLE)), [(380.0, 440.0)], earliest_start_s=600.0)

        assert [s.start_s for s in result.sections] == [760.0]

    @pytest.mark.parametrize(("gap_s", "sections"), [(6.0, 1), (12.0, 2)])
    def test_a_proven_part_closer_than_a_scene_joins_the_section_before(
        self, monkeypatch: pytest.MonkeyPatch, gap_s: float, sections: int
    ) -> None:
        # Turning Red: the roll's section ends, a blank, then the server's section goes on with more credits.
        result, _ = self._check(
            monkeypatch, spoken((600 + gap_s, 660, DARK_ROLE)), [(540.0, 660.0)], roll=(540.0, 600.0)
        )

        assert len(result.sections) == sections
        assert result.sections[0].start_s == 540.0 and result.sections[-1].end_s == 660.0

    def test_a_section_touching_a_joined_part_joins_it_too(self) -> None:
        # Bound by Honor: the roll, a proven part of the server's section 9 s on running into the answer's next section.
        roll = detector_reads.Section(11134.0, 11316.0, ("produccion",))
        part = detector_reads.Section(11325.0, 11371.0, ("songs",))
        studio = detector_reads.Section(11371.0, None, ("HOLLYWOOD PICTURES",))

        assert detector_server._joined([roll, part, studio], [part]) == [
            detector_reads.Section(11134.0, None, ("produccion", "songs", "HOLLYWOOD PICTURES"))
        ]

    def test_running_out_of_time_keeps_what_was_proven_and_says_so(self, monkeypatch: pytest.MonkeyPatch) -> None:
        words = spoken((600, 660, DARK_ROLE))

        def read(path: str, *, at_s: float, **kwargs: Any) -> list[str]:
            if at_s >= 700.0:
                raise detector.frames.DecodeTimeoutError("out of time")
            return words(at_s)

        result, _ = self._check(monkeypatch, words, [(600.0, 660.0), (700.0, 740.0)], read=read)

        assert [s.end_s for s in result.sections] == [660.0, None]
        assert result.server_sections_unread

    @pytest.mark.parametrize(
        "error",
        [
            detector.frames.GpuDecodeError("gpu"),
            detector.frames.ReadStalledError("stalled"),
            detector.TextDetUnavailableError("no detector"),
        ],
    )
    def test_a_gpu_failure_stall_or_missing_detector_is_raised(
        self, monkeypatch: pytest.MonkeyPatch, error: Exception
    ) -> None:
        monkeypatch.setattr(detector_server, "_proven_server_sections", MagicMock(side_effect=error))
        found = CreditsTextResult(760.0, None, (), (), ())
        with pytest.raises(type(error)):
            detector_server.with_server_sections(
                "/media/Movie.mkv", found, server_sections_s=[(600.0, 660.0)], decode=decode_arguments(),
                read_text=lambda planes: [], show=lambda text: None, earliest_start_s=None,
            )  # fmt: skip

    def test_a_file_no_decoder_reads_keeps_the_answer_unchecked(self, monkeypatch: pytest.MonkeyPatch) -> None:
        error = detector.frames.FrameDecodeError("unreadable")
        monkeypatch.setattr(detector_server, "_proven_server_sections", MagicMock(side_effect=error))
        found = CreditsTextResult(760.0, None, (), (), ())
        result = detector_server.with_server_sections(
            "/media/Movie.mkv", found, server_sections_s=[(600.0, 660.0)], decode=decode_arguments(),
            read_text=lambda planes: [], show=lambda text: None, earliest_start_s=None,
        )  # fmt: skip

        assert result == dataclasses.replace(found, server_sections_unread=True)

    def test_a_title_and_dedication_after_the_last_card_keep_the_servers_end(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        words = spoken((600, 606, ["Un film di", "PAOLA CORTELLESI"]), (609, 612, ["Ce ancora domani"]),
                       (612, 615, ["per Lauretta"]))  # fmt: skip
        result, _ = self._check(monkeypatch, words, [(598.0, 620.0)])

        assert result.sections[0].end_s == 620.0

    def test_story_after_the_last_card_ends_the_section_a_step_after_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        epilogue = ["He served eight years.", "He was released in 2019 and lives in Ohio."]
        words = spoken((600, 606, ["Un film di", "PAOLA CORTELLESI"]), (609, 620, epilogue))
        result, _ = self._check(monkeypatch, words, [(598.0, 620.0)])

        assert result.sections[0].end_s < 612.0

    def test_two_cards_of_characters_beside_their_actors_prove_a_part(self, monkeypatch: pytest.MonkeyPatch) -> None:
        first = ["2ND LT ARUN KHETARPAL, PVC", "AGASTYA NANDA"]
        second = ["CAPT VIJENDRA MALHOTRA (MALLU)", "LT COL HANUT SINGH", "RAHUL DEV", "VIVAAN SHAH"]
        epilogue = ["He served eight years.", "He was released in 2019 and lives in Ohio."]
        words = spoken((600, 615, first), (615, 630, second), (630, 660, epilogue))
        result, _ = self._check(monkeypatch, words, [(598.0, 660.0)])

        assert 598.0 <= result.sections[0].start_s <= 601.5
        assert 630.0 <= result.sections[0].end_s < 640.0

    def test_one_card_of_characters_beside_their_actors_proves_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        result, _ = self._check(monkeypatch, spoken((600, 660, ["LT COL HANUT SINGH", "RAHUL DEV"])), [(600.0, 660.0)])

        assert [s.start_s for s in result.sections] == [760.0]

    def test_a_card_in_the_films_original_title_is_kept_alone(self, monkeypatch: pytest.MonkeyPatch) -> None:
        epilogue = ["He served eight years.", "He was released in 2019 and lives in Ohio."]
        titles = credit_words.title_keys_of("PREZIDENTKA")
        result = self._titled(monkeypatch, spoken((600, 608, ["PREZIDENTKA"]), (608, 660, epilogue)), titles=titles)

        (title, _) = result.sections
        assert 598.0 <= title.start_s <= 601.0 and 605.0 <= title.end_s < 612.0

    def test_a_card_in_another_word_is_no_title_card_for_an_original_title(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        titles = credit_words.title_keys_of("PREZIDENTKA")
        result = self._titled(monkeypatch, spoken((600, 608, ["PREZIDENT"])), titles=titles)

        assert [s.start_s for s in result.sections] == [760.0]

    def test_find_credits_adds_the_original_title_to_a_films_title_keys(self, monkeypatch: pytest.MonkeyPatch) -> None:
        seen: dict[str, frozenset[str]] = {}
        monkeypatch.setattr(detector.frames, "container_start_s", lambda *a, **k: 0.0)
        monkeypatch.setattr(detector.frames, "keyframe_thinning", lambda *a, **k: MagicMock())
        monkeypatch.setattr(detector, "the_roll", lambda path, read: CreditsTextResult(None, None, (), (), ()))
        monkeypatch.setattr(
            detector, "with_server_sections", lambda path, found, **kw: seen.update(titles=kw["titles"]) or found
        )

        def run(is_episode: bool, original_title: str | None) -> frozenset[str]:
            detector.find_credits(
                "/media/Ms. President (2024)/Ms. President (2024).mkv", duration_ms=7_000_000,
                is_episode=is_episode, ffmpeg="ffmpeg", detect_boxes=lambda planes: [], gpu=None,
                gpu_device_path=None, read_text=lambda planes: [], original_title=original_title,
            )  # fmt: skip
            return seen["titles"]

        assert run(False, "PREZIDENTKA") == {"mspresident", "prezidentka"}
        assert run(False, None) == {"mspresident"}
        assert run(True, "PREZIDENTKA") == frozenset()

    def _titled(
        self,
        monkeypatch: pytest.MonkeyPatch,
        words: Callable[[float], list[str]],
        titles: frozenset[str] = frozenset({"themovie"}),
    ) -> CreditsTextResult:
        result, _ = self._check(
            monkeypatch, words, [(598.0, 660.0)], path="/media/The Movie (2020)/The Movie (2020).mkv", titles=titles
        )
        return result

    def test_the_films_own_title_card_before_an_epilogue_is_kept_alone(self, monkeypatch: pytest.MonkeyPatch) -> None:
        epilogue = ["He served eight years.", "He was released in 2019 and lives in Ohio."]
        result = self._titled(monkeypatch, spoken((600, 608, ["THE", "MOVIE"]), (608, 660, epilogue)))

        (title, _) = result.sections
        assert 598.0 <= title.start_s <= 601.0 and 605.0 <= title.end_s < 612.0

    def test_a_title_card_with_no_story_after_it_keeps_the_servers_end(self, monkeypatch: pytest.MonkeyPatch) -> None:
        result = self._titled(monkeypatch, spoken((600, 608, ["THE", "MOVIE"]), (608, 660, ["COME VISIT SOON"])))

        assert result.sections[0].end_s == 660.0

    def test_a_card_naming_another_film_is_no_title_card(self, monkeypatch: pytest.MonkeyPatch) -> None:
        result = self._titled(monkeypatch, spoken((600, 608, ["ANOTHER", "FILM"])))

        assert [s.start_s for s in result.sections] == [760.0]

    def test_a_server_section_of_story_text_is_dropped(self, monkeypatch: pytest.MonkeyPatch) -> None:
        epilogue = ["He served eight years.", "He was released in 2019 and lives in Ohio."]
        result, _ = self._check(monkeypatch, spoken((600, 660, epilogue)), [(600.0, 660.0)])

        assert [s.start_s for s in result.sections] == [760.0]

    def test_a_section_the_answer_covers_is_not_read(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _, fake = self._check(monkeypatch, spoken(), [(770.0, 800.0)])

        assert fake.reads == []

    def test_the_proven_part_before_the_answers_section_joins_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        result, fake = self._check(monkeypatch, spoken((700, 760, DARK_ROLE)), [(700.0, 800.0)])

        assert all(700.0 <= at_s < 760.0 for at_s in fake.reads)
        assert len(result.sections) == 1 and 700.0 <= result.sections[0].start_s <= 702.0
        assert result.sections[0].end_s is None and result.start_s == result.sections[0].start_s

    def test_a_part_of_story_text_before_the_answers_section_is_dropped(self, monkeypatch: pytest.MonkeyPatch) -> None:
        epilogue = ["He served eight years.", "He was released in 2019 and lives in Ohio."]
        result, _ = self._check(monkeypatch, spoken((700, 760, epilogue)), [(700.0, 800.0)])

        assert [(s.start_s, s.end_s) for s in result.sections] == [(760.0, None)]

    def test_with_no_roll_the_proven_sections_are_the_answer(self, monkeypatch: pytest.MonkeyPatch) -> None:
        names = spoken((900, 930, ["SIR JOHN GIELGUD"]), (930, 960, ["TREVOR HOWARD"]))
        result, fake = self._check(monkeypatch, names, [(900.0, None)], roll=None)

        assert result.start_s == result.sections[0].start_s
        assert 900.0 <= result.start_s <= 902.5
        assert result.sections[0].end_s is None
        assert len(fake.reads) <= detector_reads.SERVER_SECTION_MAX_READS + detector_server.SERVER_START_HALVINGS

    def test_nothing_before_the_earliest_start_is_read(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _, fake = self._check(monkeypatch, spoken((600, 660, DARK_ROLE)), [(600.0, 660.0)], earliest_start_s=650.0)

        assert fake.reads and min(fake.reads) >= 650.0

    def test_a_frame_the_gpu_finds_none_at_reads_as_no_text(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def nothing(path: str, *, at_s: float, gpu: str | None, **kwargs: Any) -> list[str]:
            if at_s > 900.0:
                if gpu is None:
                    return []
                raise detector.frames.GpuReadNothingError("no frame")
            return DARK_ROLE if 600.0 <= at_s < 660.0 else []

        server = [(600.0, 660.0), (880.0, None)]
        result, _ = self._check(monkeypatch, spoken(), server, roll=(760.0, 800.0), read=nothing)

        assert [s.end_s for s in result.sections] == [660.0, 800.0]

    def test_a_part_going_on_from_the_answers_section_joins_it_on_names_alone(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cast = ["Russian Soldier", "JORG ELLMER", "Agent 47", "RUPERT FRIEND"]
        result, _ = self._check(monkeypatch, spoken((700, 760, cast)), [(630.0, 760.0)], roll=(640.0, 700.0))

        assert [(s.start_s, s.end_s) for s in result.sections] == [(640.0, 760.0)]

    def test_names_alone_before_the_answers_section_are_dropped(self, monkeypatch: pytest.MonkeyPatch) -> None:
        signs = ["Russian Soldier", "JORG ELLMER"]
        result, _ = self._check(monkeypatch, spoken((700, 760, signs)), [(700.0, 800.0)])

        assert [(s.start_s, s.end_s) for s in result.sections] == [(760.0, None)]

    def test_a_short_card_between_fades_is_found(self, monkeypatch: pytest.MonkeyPatch) -> None:
        epilogue = ["Su 25 milioni di elettori,", "13 milioni furono donne."]
        words = spoken(
            (600, 627, epilogue), (627, 631, ["Un film di", "PAOLA CORTELLESI"]), (631, 660, ["per Lauretta"])
        )
        result, _ = self._check(monkeypatch, words, [(600.0, 660.0)])

        assert len(result.sections) == 2 and 624.0 <= result.sections[0].start_s <= 628.0

    def test_a_section_starting_on_a_dedication_starts_at_its_first_role(self, monkeypatch: pytest.MonkeyPatch) -> None:
        words = spoken((600, 630, ["EN MEMORIA DE", "MANUEL CHANA"]), (630, 660, DARK_ROLE))
        result, _ = self._check(monkeypatch, words, [(600.0, 660.0)])

        assert 629.0 <= result.sections[0].start_s <= 632.0

    def test_a_proven_part_joined_before_the_roll_moves_the_start_with_the_section(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        result, _ = self._check(monkeypatch, spoken((600, 700, DARK_ROLE)), [(600.0, 760.0)])

        [section] = result.sections
        assert (result.start_s, result.end_s) == (section.start_s, section.end_s)
        assert [c.credit_roll for c in detector_due.section_candidates(result, "label")] == [True]

    def test_a_scene_between_the_answers_section_and_a_proven_part_keeps_them_apart(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        result, _ = self._check(monkeypatch, spoken((730, 760, DARK_ROLE)), [(630.0, 760.0)], roll=(640.0, 700.0))

        assert len(result.sections) == 2 and 729.0 <= result.sections[1].start_s <= 733.0


ROLL_OF_NAMES = ["Eduardo Strauch RAFAEL FEDERMAN", "VALENTINO ALONSO", "TOMÁS WOLF", "AGUSTIN DELLA CORTE",
                 "ESTEBAN BIGLIARDI", "MATÍAS RECALT", "ENZO VOGRINCIC", "AGUSTÍN PARDELLA", "SOFÍA LARA",
                 "CAMILA GIANNOTTI"]  # fmt: skip


@pytest.mark.parametrize(
    ("lines", "starts"),
    [
        (ROLL_OF_NAMES, True),  # Society of the Snow's cast: a roll of names
        (["EN MEMORIA DE", *ROLL_OF_NAMES], False),  # a dedication, however many names it lists
    ],
)
def test_a_roll_of_names_can_start_a_servers_section(lines: list[str], starts: bool) -> None:
    assert cards_mod.is_roll(ROLL_OF_NAMES)
    assert detector_server._starts_section(lines) is starts
    assert detector_scene._opens_credits(lines) is starts


def test_a_roll_with_a_name_ending_in_a_full_stop_opens_the_credits() -> None:
    assert detector_scene._opens_credits([*ROLL_OF_NAMES, "Harry J. Smith Esq."])


class TestReadOn:
    """The sections going on past where the 320x180 decode ended them, and starting at the cards that open them."""

    def _read_on(
        self,
        monkeypatch: pytest.MonkeyPatch,
        words: Callable[[float], list[str]],
        *,
        start_s: float,
        sections: tuple[Section, ...],
        picture_end: float = DURATION_S,
    ) -> tuple[CreditsTextResult, CreditsTextResult]:
        fake = Fake(video_of(), words)
        monkeypatch.setattr(detector.frames, "read_text_at", fake.read_text_at)
        roll_end = next((s.end_s for s in sections if s.start_s <= start_s), None)
        found = CreditsTextResult(start_s, roll_end, (), (), (), sections=sections)
        return found, self._call(found, picture_end)

    @staticmethod
    def _call(found: CreditsTextResult, picture_end: float = DURATION_S) -> CreditsTextResult:
        return detector_sections.read_on_sections(
            "/media/Movie.mkv", found, decode=decode_arguments(), read_text=lambda planes: [], show=lambda text: None,
            picture_end=picture_end,
        )  # fmt: skip

    def test_cards_after_the_rolls_section_move_its_end(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _, result = self._read_on(
            monkeypatch, spoken((600, 700, DARK_ROLE)), start_s=500.0, sections=(Section(500.0, 600.0, ("cast",)),)
        )

        assert (result.start_s, result.end_s) == (500.0, 696.0)
        assert result.sections == (Section(500.0, 696.0, ("cast",)),)

    def test_an_opening_card_right_before_the_roll_moves_the_start(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _, result = self._read_on(
            monkeypatch, spoken((495, 500, DARK_ROLE)), start_s=500.0, sections=(Section(500.0, None, ("cast",)),)
        )

        assert result.start_s == result.sections[0].start_s == 495.5

    def test_a_start_moved_past_prose_stays_where_it_is(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # The section holds cards before the start (an epilogue was passed over): its opening card moves the section.
        _, result = self._read_on(
            monkeypatch, spoken((475, 480, DARK_ROLE)), start_s=500.0, sections=(Section(480.0, None, ("cast",)),)
        )

        assert result.sections[0].start_s == 475.5
        assert result.start_s == 500.0

    def test_another_section_going_on_leaves_the_roll_alone(self, monkeypatch: pytest.MonkeyPatch) -> None:
        sections = (Section(500.0, 600.0, ("crew",)), Section(800.0, None, ("cast",)))

        _, result = self._read_on(monkeypatch, spoken((600, 650, DARK_ROLE)), start_s=800.0, sections=sections)

        assert [s.end_s for s in result.sections] == [648.0, None]
        assert (result.start_s, result.end_s) == (800.0, None)

    def test_a_read_past_the_last_frame_on_a_gpu_reads_as_no_text(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # The sound runs on past the picture by less than the 30 s that would shorten picture_end.
        def read_text_at(path: str, *, at_s: float, gpu: str | None, **kwargs: Any) -> list[str]:
            if at_s > 985.0:
                if gpu is None:
                    return []
                raise detector.frames.GpuReadNothingError("no frame")
            return DARK_ROLE if at_s >= 900.0 else []

        monkeypatch.setattr(detector.frames, "read_text_at", read_text_at)
        found = CreditsTextResult(900.0, 955.0, (), (), (), sections=(Section(900.0, 955.0, ("cast",)),))

        result = self._call(found)

        assert (result.start_s, result.end_s) == (900.0, 979.0)

    @pytest.mark.parametrize(
        "error",
        [
            detector.frames.GpuDecodeError("gpu"),
            detector.frames.ReadStalledError("stalled"),
            detector.TextDetUnavailableError("no detector"),
        ],
    )
    def test_a_gpu_failure_stall_or_missing_detector_is_raised(
        self, monkeypatch: pytest.MonkeyPatch, error: Exception
    ) -> None:
        monkeypatch.setattr(detector.frames, "read_text_at", MagicMock(side_effect=error))
        found = CreditsTextResult(500.0, 600.0, (), (), (), sections=(Section(500.0, 600.0, ("cast",)),))

        with pytest.raises(type(error)):
            self._call(found)

    def test_a_frame_no_decoder_reads_keeps_the_sections_as_they_were(self, monkeypatch: pytest.MonkeyPatch) -> None:
        error = detector.frames.FrameDecodeError("unreadable")
        monkeypatch.setattr(detector.frames, "read_text_at", MagicMock(side_effect=error))
        found = CreditsTextResult(500.0, 600.0, (), (), (), sections=(Section(500.0, 600.0, ("cast",)),))

        assert self._call(found) == found

    def test_no_time_left_reads_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        read_text_at = MagicMock(return_value=DARK_ROLE)
        monkeypatch.setattr(detector.frames, "read_text_at", read_text_at)
        monkeypatch.setattr(detector_sections, "SECTIONS_TIMEOUT_S", 0.0)
        found = CreditsTextResult(500.0, 600.0, (), (), (), sections=(Section(500.0, 600.0, ("cast",)),))

        assert self._call(found) == found
        read_text_at.assert_not_called()

    def test_running_out_of_time_keeps_what_was_read(
        self, monkeypatch: pytest.MonkeyPatch, loguru_caplog: pytest.LogCaptureFixture
    ) -> None:
        clock = TestSectionsDeadline._Clock(step_s=60.0)
        fake = Fake(video_of(), spoken((600, 700, DARK_ROLE), (495, 500, DARK_ROLE)))
        monkeypatch.setattr(detector.frames, "read_text_at", fake.read_text_at)
        found = CreditsTextResult(500.0, 600.0, (), (), (), sections=(Section(500.0, 600.0, ("cast",)),))

        result = detector_sections.read_on_sections(
            "/media/Movie.mkv", found, decode={**decode_arguments(), "pause_check": clock},
            read_text=lambda planes: [], show=lambda text: None, picture_end=DURATION_S,
        )  # fmt: skip

        # Some extending reads happened, then the limit: the end they reached stays and no opening card is read.
        assert result.sections[0].end_s is not None and result.sections[0].end_s > 600.0
        assert result.end_s == result.sections[0].end_s
        assert result.start_s == 500.0
        assert not [at for at in fake.reads if at < 500.0]
        assert loguru_caplog.text.count("ran past") == 1


class TestEpisodeEdges:
    """A file holding several episodes has the end of each but the last read, after the servers' sections."""

    SERVER = [(600.0, 660.0)]

    def _calls(self, monkeypatch: pytest.MonkeyPatch, path: str, *, duration_ms: int) -> list[dict[str, Any]]:
        calls: list[dict[str, Any]] = []
        monkeypatch.setattr(detector.frames, "container_start_s", lambda *a, **k: 0.0)
        monkeypatch.setattr(detector.frames, "keyframe_thinning", lambda *a, **k: MagicMock())
        monkeypatch.setattr(detector, "the_roll", lambda path, read: CreditsTextResult(None, None, (), (), ()))
        monkeypatch.setattr(detector, "with_server_sections", lambda path, found, **kw: calls.append(kw) or found)
        detector.find_credits(
            path, duration_ms=duration_ms, is_episode=True, ffmpeg="ffmpeg", detect_boxes=lambda planes: [], gpu=None,
            gpu_device_path=None, read_text=lambda planes: [], server_sections_s=self.SERVER, earliest_start_s=900.0,
        )  # fmt: skip
        return calls

    @pytest.mark.parametrize("duration_ms", [2_600_000, 3_900_000], ids=["short-episodes", "long-episodes"])
    def test_each_edge_is_read_after_the_servers_sections_with_a_limit_of_its_own(
        self, monkeypatch: pytest.MonkeyPatch, duration_ms: int
    ) -> None:
        path = "/media/Show - S01E01-E02.mkv"
        ((lo_ms, hi_ms),) = detector.part_edges_ms(duration_ms, detector.episode_parts(path))
        edge = (lo_ms / 1000, hi_ms / 1000)
        reads = min(detector_reads.EDGE_MAX_READS, (edge[1] - edge[0]) / detector_reads.EDGE_STEP_S)

        server, read_edge = self._calls(monkeypatch, path, duration_ms=duration_ms)

        assert server["server_sections_s"] == self.SERVER
        assert server["earliest_start_s"] == read_edge["earliest_start_s"] == 900.0
        assert server["edges_s"] == read_edge["edges_s"] == [edge]
        assert read_edge["server_sections_s"] == [edge]
        assert read_edge["timeout_s"] == max(detector_server.SERVER_SECTIONS_TIMEOUT_S, reads * detector.EDGE_READ_S)
        assert read_edge["kind"] is detector_reads.EPISODE_EDGE
        assert "timeout_s" not in server and "kind" not in server

    @pytest.mark.parametrize(
        ("server", "kind", "steps"),
        [
            (SERVER, detector_reads.SERVER_SECTION, ("server_sections",)),
            (SERVER, detector_reads.EPISODE_EDGE, ("episode_ends",)),
            ([], detector_reads.SERVER_SECTION, ()),
        ],
        ids=["a-servers-section", "an-episodes-end", "nothing-to-read"],
    )
    def test_the_step_is_saved_whatever_it_proves(self, monkeypatch, server, kind, steps) -> None:
        monkeypatch.setattr(detector_server, "_proven_server_sections", lambda path, found, *a, **k: found)
        found = detector_server.with_server_sections(
            "/media/Movie.mkv", CreditsTextResult(None, None, (), (), ()), server_sections_s=server,
            decode=decode_arguments(), read_text=lambda planes: [], show=lambda text: None, earliest_start_s=None, kind=kind,
        )  # fmt: skip

        assert found.steps == steps

    def test_one_episode_has_no_edge(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls = self._calls(monkeypatch, "/media/Show - S01E01.mkv", duration_ms=2_600_000)

        assert [call["server_sections_s"] for call in calls] == [self.SERVER]

    def test_an_edge_running_out_of_time_leaves_the_servers_sections_checked(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        phases: list[str] = []
        monkeypatch.setattr(
            detector.frames,
            "read_text_at",
            MagicMock(side_effect=detector.frames.DecodeTimeoutError("slow")),
        )
        found = CreditsTextResult(760.0, None, (), (), ())

        result = detector_server.with_server_sections(
            "/media/Show - S01E01-E02.mkv", found, server_sections_s=[(380.0, 440.0)], decode=decode_arguments(),
            read_text=lambda planes: [], show=phases.append, earliest_start_s=600.0, edges_s=[(380.0, 440.0)],
            kind=detector_reads.EPISODE_EDGE,
        )  # fmt: skip

        assert not result.server_sections_unread
        assert phases == [detector_reads.READING_EPISODE_ENDS_PHASE]

    @pytest.mark.parametrize(
        "error", [detector.frames.DecodeTimeoutError("slow"), detector.frames.FrameDecodeError("unreadable")]
    )
    def test_the_servers_sections_left_unread_are_flagged(
        self, monkeypatch: pytest.MonkeyPatch, error: Exception
    ) -> None:
        monkeypatch.setattr(detector.frames, "read_text_at", MagicMock(side_effect=error))
        found = CreditsTextResult(760.0, None, (), (), ())

        result = detector_server.with_server_sections(
            "/media/Movie.mkv", found, server_sections_s=[(380.0, 440.0)], decode=decode_arguments(),
            read_text=lambda planes: [], show=lambda text: None, earliest_start_s=None,
        )  # fmt: skip

        assert result.server_sections_unread


CREW_CARD = ["Music Supervisor", "JANE DOE", "Special Thanks", "JOHN ROE"]


def cast_end(section: detector_reads.Section) -> float:
    assert section.end_s is not None
    return section.end_s


class TestSectionStart:
    def test_a_sections_start_walks_back_over_its_stretch_past_one_refine_window(self) -> None:
        # A Merry Little Ex-Mas: names fade in and out on black from 5050 s; the first role card was read at 5208 s, and
        # one 20 s walk stopped at 5188 s.
        rows = [(float(t), 1, 10.0, ()) for t in range(5050, 5470, 2)]
        first, last = 0, len(rows) - 1

        def one_fps(start_s: float, end_s: float) -> list:
            return [(float(t), 1, 10.0, ()) for t in range(math.ceil(start_s), math.floor(end_s) + 1) if t >= 5050]

        start = detector_sections._section_start(rows, first, last, 5208.0, one_fps)
        assert start <= 5052.0

    def test_a_sections_start_walk_stops_at_a_gap_in_its_stretch(self) -> None:
        rows = [(float(t), 1, 10.0, ()) for t in [*range(5050, 5100, 2), *range(5160, 5470, 2)]]

        def one_fps(start_s: float, end_s: float) -> list:
            return [(float(t), 1, 10.0, ()) for t in range(math.ceil(start_s), math.floor(end_s) + 1)
                    if 5050 <= t < 5100 or t >= 5160]  # fmt: skip

        start = detector_sections._section_start(rows, 0, len(rows) - 1, 5208.0, one_fps)
        assert 5155.0 <= start <= 5160.0


class TestExtended:
    def test_a_section_goes_on_while_the_frames_after_it_read_as_credit_cards(self) -> None:
        # Jackass 3.5: small credits in a corner over clips end the 320x180 roll at 4814 s; they run on to 4973 s.
        read = lambda at_s: CREW_CARD if at_s < 4973 else []  # noqa: E731
        sections = [detector_reads.Section(4709.5, 4814.0)]
        out = detector_sections._extended(sections, read, picture_end=5090.0, name="f")
        assert out[0].start_s == 4709.5 and 4950.0 <= cast_end(out[0]) < 4973.0

    def test_a_scene_right_after_a_section_ends_it_where_it_was(self) -> None:
        read = lambda at_s: []  # noqa: E731
        sections = [detector_reads.Section(100.0, 200.0), detector_reads.Section(300.0, None)]
        assert detector_sections._extended(sections, read, picture_end=900.0, name="f") == sections

    def test_a_section_goes_on_no_further_than_the_next_one(self) -> None:
        read = lambda at_s: CREW_CARD  # noqa: E731
        sections = [detector_reads.Section(100.0, 200.0), detector_reads.Section(260.0, None)]
        out = detector_sections._extended(sections, read, picture_end=900.0, name="f")
        assert cast_end(out[0]) <= 260.0 and out[1] == sections[1]

    def test_credits_read_to_the_picture_end_run_to_the_files_end(self) -> None:
        read = lambda at_s: CREW_CARD  # noqa: E731
        out = detector_sections._extended([detector_reads.Section(100.0, 200.0)], read, picture_end=230.0, name="f")
        assert out[0].end_s is None


class TestBridged:
    def test_the_endings_legal_card_bridges_two_sections(self) -> None:
        # Bound by Honor: the copyright card between the music credits and the distributor's card reads as sentences.
        legal = ["Tuis motion picture was created by Vato de Atole Productions, Inc.",
                 "for purposes of copyright law in the Unlted Kingdom.", "Distributed By", "BUENA VISTA PICTURES"]  # fmt: skip
        sections = [detector_reads.Section(11142.0, 11354.0), detector_reads.Section(11371.0, None)]
        out = detector_sections._bridged(sections, lambda at_s: legal, "f")
        assert out == [detector_reads.Section(11142.0, None)]

    def test_an_epilogue_sentence_still_bridges_nothing(self) -> None:
        epilogue = ["He was released in 1994 and returned to his family in Ohio."]
        sections = [detector_reads.Section(100.0, 200.0), detector_reads.Section(230.0, None)]
        assert detector_sections._bridged(sections, lambda at_s: epilogue, "f") == sections


class TestIsCard:
    def test_one_legal_word_in_an_epilogue_sentence_is_no_card(self) -> None:
        assert not detector_rows.is_card(
            ["He sold the motion picture rights in 1994 and never wrote another word again."]
        )


class TestFromCardsBefore:
    def test_a_shows_logo_right_before_its_credits_starts_them(self) -> None:
        # Sons of Anarchy: "SONS OF" from 3121 s to 3125 s, black, then the cast at 3127.5 s.
        def read(at_s: float) -> list[str]:
            return ["SONS OF"] if 3121.0 <= at_s <= 3125.5 else []

        sections = [detector_reads.Section(3127.5, None)]
        out = detector_scene.from_cards_before(sections, read, frozenset({"sonsofanarchy"}))
        assert out == [detector_reads.Section(3121.5, None)]

    def test_other_words_before_the_credits_stop_the_look_for_the_title(self) -> None:
        def read(at_s: float) -> list[str]:
            return ["We'll be back tomorrow."] if at_s > 3123.0 else ["SONS OF ANARCHY"]

        sections = [detector_reads.Section(3127.5, None)]
        assert detector_scene.from_cards_before(sections, read, frozenset({"sonsofanarchy"})) == sections

    def test_no_title_before_the_credits_leaves_them(self) -> None:
        sections = [detector_reads.Section(100.0, None)]
        assert detector_scene.from_cards_before(sections, lambda at_s: [], frozenset({"sonsofanarchy"})) == sections

    def test_a_caption_that_is_not_the_title_leaves_the_sections_as_they_are(self) -> None:
        sections = [detector_reads.Section(100.0, None)]
        assert (
            detector_scene.from_cards_before(sections, lambda at_s: ["Some caption"], frozenset({"title"})) == sections
        )

    def test_a_directed_by_card_right_before_the_credits_opens_them(self) -> None:
        # 20th Century Women: "WRITTEN & DIRECTED BY" at 6730 s, then the producers' card the roll starts on.
        def read(at_s: float) -> list[str]:
            if at_s >= 6733.0:
                return ["PRODUCED BY", "MEGAN ELLISON, p.g.a.", "ANNE CAREY, p.g.a."]
            return ["WRITTEN & DIRECTED BY MIKE MILLS"] if at_s >= 6729.5 else []

        out = detector_scene.from_cards_before([detector_reads.Section(6733.0, None)], read, frozenset())
        assert out == [detector_reads.Section(6730.0, None)]

    def test_the_starts_moved_before_the_time_ran_out_are_kept(self) -> None:
        def read(at_s: float) -> list[str]:
            if at_s < 6731.0:
                raise detector.frames.DecodeTimeoutError("out of time")
            return ["WRITTEN & DIRECTED BY MIKE MILLS"]

        sections = [detector_reads.Section(6733.0, 6800.0), detector_reads.Section(6900.0, None)]
        out = detector_scene.from_cards_before(sections, read, frozenset())
        assert out == [detector_reads.Section(6731.5, 6800.0), sections[1]]

    def test_a_role_read_without_its_space_opens_the_credits(self) -> None:
        def read(at_s: float) -> list[str]:
            if at_s >= 6164.0:
                return ["EXECUTIVE PRODUCERS", "JEFF SKOLL", "DAVID LINDE"]
            return ["PRODUCEDBY", "DAVID BYRNE"] if at_s >= 6161.0 else []

        out = detector_scene.from_cards_before([detector_reads.Section(6164.0, None)], read, frozenset())
        assert out == [detector_reads.Section(6161.0, None)]

    def test_a_cast_heading_read_with_a_full_size_kana_opens_the_credits(self) -> None:
        def read(at_s: float) -> list[str]:
            if at_s >= 1256.0:
                return ["脚本", "岸本卓", "演出", "井端義秀"]
            return ["キヤスト", "坂本太郎", "杉田智和"] if at_s >= 1248.0 else []

        out = detector_scene.from_cards_before([detector_reads.Section(1256.0, None)], read, frozenset())
        assert out == [detector_reads.Section(1248.5, None)]

    def test_a_cast_list_in_japanese_with_no_heading_opens_the_credits(self) -> None:
        names = [
            "ディアス",
            "松田健一郎",
            "アルナー",
            "若山詩音",
            "クラウス",
            "坂泰斗",
            "セナイ",
            "伊藤美来",
            "アイハン",
        ]

        def read(at_s: float) -> list[str]:
            if at_s >= 1337.0:
                return ["キャスト", *names]
            return names if at_s >= 1335.0 else ["夕焼けの街で君を待っていたんだよ。"]

        out = detector_scene.from_cards_before([detector_reads.Section(1337.0, None)], read, frozenset())
        assert out == [detector_reads.Section(1335.5, None)]

    def test_a_caption_sharing_the_first_cards_words_opens_nothing(self) -> None:
        # Be Natural: a documentary card at the start, "EN L'AIR" / "1975" on screen before it.
        def read(at_s: float) -> list[str]:
            if at_s >= 5643.0:
                return ["EN L'AIR", "1975", "NICOLE LISE BERNHEIM", "CLAIRE CLOUZOT"]
            return ["EN L'AIR", "1975", "Who is Alice Guy?"]

        sections = [detector_reads.Section(5643.0, None)]
        assert detector_scene.from_cards_before(sections, read, frozenset()) == sections

    def test_a_role_word_alone_on_a_sign_opens_nothing(self) -> None:
        def read(at_s: float) -> list[str]:
            return ["EXECUTIVE PRODUCERS", "JEFF SKOLL", "DAVID LINDE"] if at_s >= 100.0 else ["DIRECTOR"]

        sections = [detector_reads.Section(100.0, None)]
        assert detector_scene.from_cards_before(sections, read, frozenset()) == sections

    def test_running_out_of_time_keeps_the_sections_already_moved(self) -> None:
        def read(at_s: float) -> list[str]:
            if at_s > 150.0:
                return ["WRITTEN BY", "JANE DOE"]
            raise detector.frames.DecodeTimeoutError("out of time")

        sections = [detector_reads.Section(200.0, 250.0), detector_reads.Section(100.0, 140.0)]
        out = detector_scene.from_cards_before(sections, read, frozenset())
        assert [s.start_s for s in out] == [188.0, 100.0]

    def test_a_section_after_another_walks_back_no_further_than_its_end(self) -> None:
        def read(at_s: float) -> list[str]:
            return ["WRITTEN BY", "JANE DOE"]

        sections = [detector_reads.Section(50.0, 96.0), detector_reads.Section(100.0, None)]
        out = detector_scene.from_cards_before(sections, read, frozenset())
        assert out[1] == detector_reads.Section(97.0, None)
