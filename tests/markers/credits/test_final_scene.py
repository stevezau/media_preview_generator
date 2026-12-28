"""Credits whose first names are shown over the closing scene start after it (#620): the rule on what a second shows and
whether someone speaks, and the detector's step around it (a fake decode and a fake speech helper, no ffmpeg)."""

from __future__ import annotations

import dataclasses
from typing import Any

import numpy as np
import pytest

from media_preview_generator.marker_types import MIN_SEGMENT_MS
from media_preview_generator.markers.credits import detector, detector_due, detector_scene, final_scene, frames
from media_preview_generator.markers.credits.cards import RETRY_SCALE
from media_preview_generator.markers.credits.detector_reads import CreditsTextResult, Section
from media_preview_generator.markers.decide_chapters import chapter_hint, chapter_over_story
from media_preview_generator.media.ffprobe import AudioStream, ProbeError, ProbeStalledError
from media_preview_generator.voice import analyze as voice_analyze

EPISODE = "/media/Show/Season 01/Show (2020) - S01E01.mkv"
DURATION_S = 1300.0


def footage(seed: int = 1) -> np.ndarray:
    return np.random.default_rng(seed).integers(20, 220, size=(180, 320), dtype=np.uint8)


def card(ground: int = 0, ink: int = 255) -> np.ndarray:
    plane = np.full((180, 320), ground, dtype=np.uint8)
    plane[80:100, 100:220] = ink
    return plane


def shot(place: int, framing: int) -> np.ndarray:
    """One NV12 frame of a place (its light and colours) filmed from one angle (how the picture is laid out)."""
    rng = np.random.default_rng(framing)
    light = np.repeat(np.repeat(rng.integers(0, 2, size=(6, 8)), 30, axis=0), 40, axis=1)
    grain = np.random.default_rng(0).integers(0, 30, size=(180, 320))
    luma = (np.where(light, 60, 20) + 40 * place + grain).astype(np.uint8)
    chroma = np.full((90, 320), 128, dtype=np.uint8)
    chroma[:, 0::2], chroma[:, 1::2] = 100 + 14 * place, 150 - 14 * place
    return np.concatenate([luma, chroma])


def night(darkest: int = 19) -> np.ndarray:
    """People in a car at night: almost all of it within a few near-black values, with lettering at the bottom."""
    plane = np.full((180, 320), darkest, dtype=np.uint8)
    plane[:, 140:230] += 1
    plane[:, 230:] += 3
    plane[150:160, 40:100] = 235
    return plane


SCENE, CARD = False, True


class TestIsPlain:
    @pytest.mark.parametrize("ground, ink", [(0, 255), (255, 0), (16, 235), (120, 121)])
    def test_a_card_on_any_plain_ground(self, ground: int, ink: int) -> None:
        assert final_scene.is_plain(card(ground, ink))

    def test_a_dark_scene_is_not_a_black_card(self) -> None:
        # A night scene keeps to a handful of near-black values; a black card holds one.
        night = np.random.default_rng(1).integers(0, 8, size=(180, 320), dtype=np.uint8)
        assert not final_scene.is_plain(night)
        assert final_scene.is_plain(np.full((180, 320), 1, dtype=np.uint8))

    def test_footage_is_not_plain(self) -> None:
        assert not final_scene.is_plain(footage())

    def test_names_beside_a_picture_are_not_plain(self) -> None:
        plane = card()
        plane[:, 160:] = footage()[:, 160:]
        assert not final_scene.is_plain(plane)

    def test_the_same_grounds_brightness_counts_once(self) -> None:
        # 80 % of the frame on one brightness: a second peak on its shoulder must not count it again.
        plane = footage()
        plane[:144] = 40
        assert not final_scene.is_plain(plane)


class TestShowsCards:
    @pytest.mark.parametrize("darkest", [16, 19, 21])
    def test_a_night_scene_just_above_black_is_not_cards(self, darkest: int) -> None:
        # Brooklyn Nine-Nine S03E14 and S03E18: pixel by pixel these seconds are as plain as a card.
        assert final_scene.is_plain(night(darkest))
        assert final_scene.shows_cards([night(darkest)] * 2 + [card()] * 2) == [False, False, True, True]

    def test_a_lone_dark_second_is_a_fade_to_black(self) -> None:
        # Bunheads S01E17: its last scene fades out for one second before a 3 s card.
        assert final_scene.shows_cards([footage(), night(), card()]) == [False, True, True]

    def test_glowing_names_on_black_are_cards(self) -> None:
        # Looking S02E02: neon lettering whose glow is a little lighter than the black around it.
        page = np.full((180, 320), 16, dtype=np.uint8)
        page[60:120, 80:240] = 20
        page[80:100, 100:220] = 70
        assert final_scene.shows_cards([page] * 2) == [True, True]

    @pytest.mark.parametrize("bars", [16, None])
    @pytest.mark.parametrize("ground, shares", [(16, (0.4, 0.3, 0.3)), (20, (0.2, 0.6, 0.2)), (22, (0.0, 1.0, 0.0))])
    def test_names_on_a_grainy_dark_page_are_cards(
        self, ground: int, shares: tuple[float, float, float], bars: int | None
    ) -> None:
        # Under the Bridge S01E01 and Invisible Boys S01E03: near-black pages with grain, between black bars.
        grain = np.random.default_rng(1).choice(np.arange(3, dtype=np.uint8), size=(180, 320), p=shares)
        page = ground + grain
        page[60:120, 120:200] = 235
        if bars is not None:
            page[:20] = page[160:] = bars
        assert final_scene.shows_cards([page] * 2) == [True, True]

    def test_a_grey_card_in_close_shades_is_a_card(self) -> None:
        # Only a near-black picture can be a night scene.
        grey = np.full((180, 320), 60, dtype=np.uint8)
        grey[:, 140:230] = 61
        grey[:, 230:] = 63
        assert final_scene.shows_cards([grey] * 2) == [True, True]

    def test_no_seconds(self) -> None:
        assert final_scene.shows_cards([]) == []


class TestSceneEnd:
    def test_a_scene_under_the_names_ends_at_the_logos(self) -> None:
        # Brooklyn Nine-Nine: names from 38 s before the end, the scene until 8 s before it.
        assert final_scene.scene_end([SCENE] * 30 + [CARD] * 8) == 30

    def test_credits_that_open_on_cards_have_no_scene(self) -> None:
        assert final_scene.scene_end([CARD] * 3 + [SCENE] * 20 + [CARD] * 20) is None

    def test_a_cut_to_black_inside_the_scene_is_not_its_end(self) -> None:
        assert final_scene.scene_end([SCENE] * 10 + [CARD] * 2 + [SCENE] * 20 + [CARD] * 10) == 32

    def test_one_plain_second_just_before_the_end_of_the_scene_is_not_its_end(self) -> None:
        assert final_scene.scene_end([SCENE] * 10 + [CARD] + [SCENE] * 5 + [CARD] * 20) == 16

    def test_footage_that_never_gives_way_is_a_scene_to_the_end(self) -> None:
        assert final_scene.scene_end([SCENE] * 40) == 40

    @pytest.mark.parametrize("scene_s, expected", [(5, None), (6, 6)])
    def test_a_short_lead_in_is_no_scene(self, scene_s: int, expected: int | None) -> None:
        # Cops: real cards 5 s after the names start.
        assert final_scene.scene_end([SCENE] * scene_s + [CARD] * 20) == expected

    @pytest.mark.parametrize("scene_s, expected", [(75, 75), (76, None)])
    def test_an_ending_song_is_too_long_to_be_a_scene(self, scene_s: int, expected: int | None) -> None:
        assert final_scene.scene_end([SCENE] * scene_s) == expected
        assert final_scene.scene_end([SCENE] * scene_s + [CARD] * 20) == expected

    def test_the_seconds_past_those_looked_at_never_change_the_answer(self) -> None:
        # What lets the detector decode no further: over random stretches, from mostly footage to mostly cards.
        rng = np.random.default_rng(620)
        for _ in range(3000):
            plain = (rng.random(int(rng.integers(1, 320))) < rng.random()).tolist()
            assert final_scene.scene_end(plain) == final_scene.scene_end(plain[: final_scene.LOOKED_AT_S]), plain

    def test_nothing_read_has_no_scene(self) -> None:
        assert final_scene.scene_end([]) is None

    def test_what_is_left_is_always_long_enough_for_a_marker(self) -> None:
        assert final_scene.MIN_CREDITS_LEFT_S * 1000 >= MIN_SEGMENT_MS


class TestIsSpoken:
    @pytest.mark.parametrize("talking_s, expected", [(9, True), (8, False), (0, False)])
    def test_people_talk_through_a_scene(self, talking_s: int, expected: bool) -> None:
        assert final_scene.is_spoken([True] * talking_s + [False] * (30 - talking_s)) is expected

    @pytest.mark.parametrize("quiet_s, expected", [(12, True), (13, False)])
    def test_talk_that_only_begins_later_is_a_preview_after_the_credits(self, quiet_s: int, expected: bool) -> None:
        # One Piece: the ending song under the names for 26 s, then the next episode's preview.
        assert final_scene.is_spoken([False] * quiet_s + [True] * 40) is expected

    @pytest.mark.parametrize("quiet_s, expected", [(12, True), (13, False)])
    def test_a_long_quiet_between_talk_is_credits_and_then_a_preview(self, quiet_s: int, expected: bool) -> None:
        # Oshi no Ko: 22 s with talk, 42 s of the ending without a word, then the next episode's preview.
        assert final_scene.is_spoken([True] * 20 + [False] * quiet_s + [True] * 20) is expected

    def test_the_scenes_last_words_can_be_long_before_its_end(self) -> None:
        assert final_scene.is_spoken([True] * 20 + [False] * 20)

    def test_no_sound_is_no_scene(self) -> None:
        assert not final_scene.is_spoken([])


class TestCarriesOn:
    """The scene playing before the names goes on behind them: the same place, cut from shot to shot."""

    BEFORE = [shot(0, framing) for framing in (1, 1, 2, 2, 1, 1, 2, 2)]

    def carries_on(self, before: list[np.ndarray], scene: list[np.ndarray]) -> bool:
        return final_scene.carries_on([final_scene.look(f) for f in before], [final_scene.look(f) for f in scene])

    def test_the_same_place_from_new_angles_carries_on(self) -> None:
        assert self.carries_on(self.BEFORE, [shot(0, framing) for framing in (3, 3, 4, 4, 5, 5, 3, 3)])

    def test_another_place_is_a_backdrop(self) -> None:
        assert not self.carries_on(self.BEFORE, [shot(3, framing) for framing in (3, 3, 4, 4, 5, 5, 3, 3)])

    @pytest.mark.parametrize("same_s, expected", [(5, True), (4, False)])
    def test_a_quarter_of_the_scene_in_the_same_place_is_enough(self, same_s: int, expected: bool) -> None:
        # Brooklyn Nine-Nine S03E22 cuts between the bar and a hospital room under its names.
        scene = [shot(0 if s < same_s else 3, 3 + s % 4) for s in range(20)]
        assert self.carries_on(self.BEFORE, scene) is expected

    @pytest.mark.parametrize("held_s, expected", [(10, True), (11, False)])
    def test_one_held_shot_is_a_backdrop(self, held_s: int, expected: bool) -> None:
        # Detectorists rolls its names over the tree the scene ended on.
        assert self.carries_on(self.BEFORE, [shot(0, 3)] * held_s + [shot(0, 4)] * 3) is expected

    def test_a_held_black_picture_is_one_shot(self) -> None:
        black = np.concatenate([np.full((180, 320), 16, np.uint8), np.full((90, 320), 128, np.uint8)])
        scene = [shot(0, 3)] * 8
        assert self.carries_on(self.BEFORE, [*scene, *[black] * 10])
        assert not self.carries_on(self.BEFORE, [*scene, *[black] * 11])

    def test_cuts_are_seen_in_the_dark(self) -> None:
        # The Son S02E08: a gathering at night for 35 s, whose light spreads no wider than 5 to 7 values.
        def at_night(framing: int) -> np.ndarray:
            frame = shot(0, framing)
            frame[:180] = 14 + frame[:180] // 4
            return frame

        scene = [at_night(framing) for framing in (3, 4, 5) for _ in range(8)]
        assert 4 < scene[0][:180].std() < 8
        assert self.carries_on([at_night(framing) for framing in (1, 1, 2, 2, 1, 1, 2, 2)], scene)

    def test_black_before_the_names_tells_nothing(self) -> None:
        black = np.concatenate([np.full((180, 320), 16, np.uint8), np.full((90, 320), 128, np.uint8)])
        assert not self.carries_on([black] * 8, [black] * 8)

    def test_too_little_before_the_names_tells_nothing(self) -> None:
        assert not self.carries_on(self.BEFORE[:2], [shot(0, framing) for framing in (3, 4, 5, 3, 4, 5)])


class TestShowsPages:
    """A page of names is credits whatever plays behind it; over a scene names keep to an edge."""

    CAPTION = ((20, 140, 90, 150), (20, 155, 120, 165))
    PAGE = ((100, 20, 220, 30), (100, 90, 220, 100), (100, 150, 220, 160))

    @pytest.mark.parametrize("pages, expected", [(1, False), (2, True), (8, True)])
    def test_a_quarter_of_the_seconds_with_text(self, pages: int, expected: bool) -> None:
        # A page now and then is a sign or a phone in the scene.
        shown = [self.PAGE] * pages + [self.CAPTION] * (8 - pages) + [()] * 20
        assert final_scene.shows_pages(shown) is expected

    @pytest.mark.parametrize("bottom, expected", [(98, False), (99, True)])
    def test_a_page_covers_more_than_half_the_frames_height(self, bottom: int, expected: bool) -> None:
        assert final_scene.shows_pages([((0, 0, 50, 10), (0, 80, 50, bottom))]) is expected

    def test_no_text_is_no_page(self) -> None:
        assert not final_scene.shows_pages([(), ()]) and not final_scene.shows_pages([])


class TestOnPanels:
    """Names on a ground of their own beside a picture are cards; on a flat part of footage they aren't for long."""

    NAMES = ((20, 60, 110, 68), (20, 80, 120, 88))

    def panel(self, seed: int = 1, *, ground: int = 90, edge: int = 160, names: bool = True) -> np.ndarray:
        """A plain panel up to ``edge``, with lettering, and moving footage beside it."""
        plane = footage(seed)
        plane[:, :edge] = ground
        for left, top, right, bottom in self.NAMES if names else ():
            plane[top : bottom + 1, left : right + 1 : 2] = 255
        return plane

    @pytest.mark.parametrize("ground", [0, 16, 90, 235])
    def test_names_on_a_panel_beside_a_picture(self, ground: int) -> None:
        planes = [self.panel(seed, ground=ground) for seed in range(3)]
        assert final_scene.on_panels(planes, [self.NAMES] * 3) == [True] * 3

    def test_names_over_footage(self) -> None:
        assert final_scene.on_panels([footage(1), footage(2)], [self.NAMES] * 2) == [False, False]

    def test_names_mostly_on_the_picture(self) -> None:
        beside = ((180, 20, 300, 28), (180, 60, 300, 68), (180, 90, 300, 98))
        assert final_scene.on_panels([self.panel()], [(self.NAMES[0], *beside)]) == [False]

    @pytest.mark.parametrize("edge, expected", [(36, False), (52, True)])
    def test_a_patch_around_one_name_is_no_panel(self, edge: int, expected: bool) -> None:
        # A wall or a sleeve behind a caption covers less than a seventh of the picture.
        plane = self.panel(edge=edge, names=False)
        assert final_scene.on_panels([plane], [((6, 60, 30, 68),)]) == [expected]

    def test_a_panel_between_two_names_is_still_one(self) -> None:
        planes = [self.panel(1), self.panel(2, names=False), self.panel(3)]
        assert final_scene.on_panels(planes, [self.NAMES, (), self.NAMES]) == [True] * 3

    def test_a_cut_from_the_panel_ends_it(self) -> None:
        # Without names nothing says the new picture has a panel, even one that comes back.
        planes = [self.panel(1), footage(2), self.panel(3, names=False), self.panel(4)]
        assert final_scene.on_panels(planes, [self.NAMES, (), (), self.NAMES]) == [True, False, False, True]

    def test_drawings_boxed_as_names_beside_a_panel_dont_end_it(self) -> None:
        # Bob's Burgers S08E01: the text detector boxes most of the small drawings beside the names.
        drawings = ((180, 20, 300, 28), (180, 60, 300, 68), (180, 90, 300, 98))
        planes = [self.panel(seed) for seed in range(3)]
        assert final_scene.on_panels(planes, [self.NAMES, (*self.NAMES[:1], *drawings), self.NAMES]) == [True] * 3

    def test_names_on_the_picture_after_a_cut_from_the_panel(self) -> None:
        planes = [self.panel(1), footage(2), footage(3)]
        assert final_scene.on_panels(planes, [self.NAMES] * 3) == [True, False, False]

    def test_names_over_the_picture_between_black_bars(self) -> None:
        # The bars are there in every shot: a caption in one is no reason to take the names after it for credits.
        planes = [footage(seed) for seed in range(4)]
        for plane in planes:
            plane[:24] = plane[-24:] = 16
        caption = ((100, 163, 200, 170),)
        assert final_scene.on_panels(planes, [caption, self.NAMES, self.NAMES, ()]) == [True, False, False, False]

    def test_names_on_a_new_panel_that_holds_the_old_one(self) -> None:
        # The third second still has the first panel, not the wider one the second second's names stand on.
        planes = [self.panel(1, edge=130), self.panel(2, edge=200), self.panel(3, edge=130, names=False)]
        assert final_scene.on_panels(planes, [self.NAMES, self.NAMES, ()]) == [True, True, False]

    def test_no_names_before_the_first_is_no_panel(self) -> None:
        assert final_scene.on_panels([self.panel(names=False)], [()]) == [False]

    def test_text_over_the_whole_picture_has_no_ground(self) -> None:
        assert final_scene.on_panels([footage()], [((0, 0, 319, 179),)]) == [False]


class TestPanelStart:
    """A panel is laid out for the credits, so it stays; a dark shot that passes for one is gone at the next cut."""

    FOOTAGE, PANEL = False, True

    def test_credits_laid_out_beside_a_picture_from_the_start(self) -> None:
        assert final_scene.panel_start([self.PANEL] * 36) == 0

    def test_a_short_stretch_all_on_a_panel(self) -> None:
        assert final_scene.panel_start([self.PANEL] * 8) == 0

    def test_a_scene_and_then_a_panel(self) -> None:
        assert final_scene.panel_start([self.FOOTAGE] * 18 + [self.PANEL] * 20) == 18

    @pytest.mark.parametrize("panel_s, expected", [(14, None), (15, 20)])
    def test_the_last_shot_is_too_short_to_be_a_panel(self, panel_s: int, expected: int | None) -> None:
        assert final_scene.panel_start([self.FOOTAGE] * 20 + [self.PANEL] * panel_s) == expected

    def test_a_dark_shot_among_others_is_no_panel(self) -> None:
        # How Not to Get Rid of a Body S01E02: an interview on black, then the rest of the story.
        assert final_scene.panel_start([self.PANEL] * 12 + [self.FOOTAGE] * 40) is None

    @pytest.mark.parametrize("lost, expected", [(7, 0), (8, None)])
    def test_the_panel_holds_for_most_of_what_is_left(self, lost: int, expected: int | None) -> None:
        # The logos after Bob's Burgers' names are no panel; the dark shots of Disaster Autopsy S01E04 are for 61%.
        assert final_scene.panel_start([self.PANEL] * 13 + [self.FOOTAGE] * lost) == expected

    def test_one_second_on_a_plain_ground_starts_nothing(self) -> None:
        assert final_scene.panel_start([self.PANEL, self.FOOTAGE] + [self.PANEL] * 20) == 2

    def test_nothing_read(self) -> None:
        assert final_scene.panel_start([]) is None


class Step:
    """:func:`detector_scene.without_scenes` over what each second shows (``True``: a card) from ``start_s`` on.
    ``before``: the place the seconds before the names show; the names' own scene is place 0."""

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, plain: list[bool], *, talk: float = 1.0, before: int = 3
    ) -> None:
        self.plain = plain
        self.before = before
        self.dark = range(0)
        self.panel = range(0)
        self.decodes: list[tuple[float, float]] = []
        self.heard: list[tuple[int, int, float]] = []
        self.scales: list[int] = []
        self.limits: list[dict[str, Any]] = []
        self.cancel = lambda: False
        self.pause = lambda: False
        self.talk = talk
        self.decode_error: Exception | None = None
        self.voice_errors: dict[int, Exception] = {}
        self.start_s = DURATION_S - len(plain)
        self.text: tuple[tuple[int, int, int, int], ...] = TestShowsPages.CAPTION
        monkeypatch.setattr(frames, "decode_rows", self._decode)
        monkeypatch.setattr(voice_analyze, "run", self._listen)
        monkeypatch.setattr(detector_scene, "audio_streams", lambda path, **_: [AudioStream(1, "av3a", 6), AudioStream(2, "aac", 2)])  # fmt: skip

    def _decode(self, path: str, *, start_s: float, length_s: float, detect_boxes: Any, **kwargs: Any) -> list:
        assert kwargs["fps"] == 1 and not kwargs["keyframes_only"]
        self.decodes.append((start_s, length_s))
        if self.decode_error is not None:
            raise self.decode_error
        if not kwargs.get("with_colour"):
            assert detect_boxes == self.detect_boxes
            self.scales.append(kwargs["scale"])
            return [(start_s + s, len(self.text), 100.0, self.text) for s in range(int(length_s))]
        first = int(start_s - self.start_s)
        seconds = range(first, first + int(length_s))
        shown = np.stack([self._shows(at) for at in seconds])
        assert len(detect_boxes(shown)) == len(seconds)
        return []

    def detect_boxes(self, planes: np.ndarray) -> list:
        raise AssertionError("the fake decode answers for it")

    def _shows(self, at: int) -> np.ndarray:
        if -final_scene.BEFORE_S <= at < 0:
            return shot(self.before, at // 2 % 4)
        if at in self.dark:
            return np.concatenate([night(), np.full((90, 320), 128, np.uint8)])
        if 0 <= at < len(self.plain) and self.plain[at] is SCENE:
            frame = shot(0, 4 + at // 2 % 4)
            if at in self.panel:
                frame[:180, :160] = 90
            return frame
        return np.concatenate([card(), np.full((90, 320), 128, np.uint8)])

    def _listen(self, ffmpeg: str, path: str, index: int, seconds: int, *, start_s: float, **limits: Any) -> list[bool]:
        self.heard.append((index, seconds, start_s))
        self.limits.append(limits)
        if index in self.voice_errors:
            raise self.voice_errors[index]
        return [second < self.talk * seconds for second in range(seconds)]

    def run(self, found: CreditsTextResult | None = None) -> CreditsTextResult:
        found = found or self.found()
        decode = {
            "ffmpeg": "/ff", "gpu": None, "gpu_device_path": None, "cancel_check": self.cancel, "start_time_s": 0.0,
            "download_format": None, "pause_check": self.pause, "ffmpeg_threads": None, "progress_callback": None,
            "detect_boxes": self.detect_boxes, "duration_s": DURATION_S,
        }  # fmt: skip
        return detector_scene.without_scenes(EPISODE, found, decode=decode, show=lambda _: None, picture_end=DURATION_S)

    def found(self, end_s: float | None = None) -> CreditsTextResult:
        section = Section(self.start_s, end_s, ("co-producer",))
        return CreditsTextResult(self.start_s, end_s, (), (), (), sections=(section,))


class TestTheDetectorsStep:
    def test_the_start_moves_past_the_scene_and_keeps_the_words(self, monkeypatch: pytest.MonkeyPatch) -> None:
        step = Step(monkeypatch, [SCENE] * 30 + [CARD] * 8)
        result = step.run()
        assert (result.start_s, result.end_s, result.scene_start_s) == (1292.0, None, 1262.0)
        assert result.sections == (Section(1292.0, None, ("co-producer",)),)

    @pytest.mark.parametrize("talk", [1.0, 0.2], ids=["the-start-moves", "music-keeps-it"])
    def test_names_over_a_picture_are_saved_as_a_checked_scene(self, monkeypatch, talk: float) -> None:
        assert Step(monkeypatch, [SCENE] * 30 + [CARD] * 8, talk=talk).run().steps == ("scene",)

    def test_credits_that_open_on_cards_checked_no_scene(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert Step(monkeypatch, [CARD] * 38).run().steps == ()

    def test_a_long_section_is_decoded_only_as_far_as_the_answer_looks(self, monkeypatch) -> None:
        step = Step(monkeypatch, [SCENE] * 30 + [CARD] * 300)
        assert step.run().start_s == DURATION_S - 300
        assert step.decodes[1] == (step.start_s, final_scene.LOOKED_AT_S)

    def test_only_the_scenes_own_seconds_are_listened_to(self, monkeypatch: pytest.MonkeyPatch) -> None:
        step = Step(monkeypatch, [SCENE] * 30 + [CARD] * 8)
        step.run()
        assert step.heard == [(1, 30, 1262.0)]

    def test_listening_obeys_the_jobs_cancel_pause_and_the_steps_time_limit(self, monkeypatch) -> None:
        step = Step(monkeypatch, [SCENE] * 30 + [CARD] * 8)
        step.run()
        limits = step.limits[0]
        assert limits["cancel_check"] is step.cancel and limits["pause_check"] is step.pause
        assert 0 < limits["timeout_s"] <= detector_scene.FINAL_SCENE_TIMEOUT_S

    def test_music_under_the_names_keeps_the_start(self, monkeypatch: pytest.MonkeyPatch) -> None:
        step = Step(monkeypatch, [SCENE] * 30 + [CARD] * 8, talk=0.2)
        assert step.run() == step.found()

    def test_a_scene_that_turns_dark_goes_on_to_its_end(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Brooklyn Nine-Nine S03E14: the last 10 s are at night in a car, where the credits used to start.
        step = Step(monkeypatch, [SCENE] * 30 + [CARD] * 8)
        step.dark = range(19, 30)
        assert step.run().start_s == DURATION_S - 8

    def test_a_scene_that_turns_dark_at_the_end_of_the_opening_is_still_one(self, monkeypatch) -> None:
        # Two of the first six seconds are cards; the sixth is the first of a night scene, not a third card.
        step = Step(monkeypatch, [CARD] * 2 + [SCENE] * 28 + [CARD] * 8)
        step.dark = range(5, 30)
        assert step.run().start_s == DURATION_S - 8

    def test_a_quiet_scene_that_carries_on_moves_the_start(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Brooklyn Nine-Nine S06E14: two men eat under the names without a word.
        step = Step(monkeypatch, [SCENE] * 24 + [CARD] * 8, talk=0.0, before=0)
        assert step.run().start_s == DURATION_S - 8

    def test_pages_of_names_over_the_same_place_are_credits(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # You Can't Ask That: its credits roll over the backdrop its guests sat in front of.
        step = Step(monkeypatch, [SCENE] * 24 + [CARD] * 8, talk=0.0, before=0)
        step.text = TestShowsPages.PAGE
        assert step.run() == step.found()

    @pytest.mark.parametrize("talk, cards_s", [(1.0, 0), (1.0, 8), (0.5, 0), (0.0, 8)])
    def test_names_on_a_panel_beside_the_picture_are_credits(self, monkeypatch, talk: float, cards_s: int) -> None:
        # Bob's Burgers S09E06 and S09E08: the ending song beside a drawing is heard as talk.
        step = Step(monkeypatch, [SCENE] * 36 + [CARD] * cards_s, talk=talk, before=0)
        step.panel = range(36)
        assert step.run() == step.found()
        assert step.heard == []

    def test_the_credits_start_at_the_panel_after_a_scene(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Trust Me, I'm a Doctor S08E06: the presenter talks for 18 s, then the names scroll beside the next programme.
        step = Step(monkeypatch, [SCENE] * 38)
        step.panel = range(18, 38)
        result = step.run()
        assert (result.start_s, result.scene_start_s, result.story_spans) == (step.start_s + 18, step.start_s, ())
        assert step.heard == [(1, 18, step.start_s)]

    def test_a_shot_that_passes_for_a_panel_is_still_the_scene(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Mayday S21E02: names on the dark side of an interview.
        step = Step(monkeypatch, [SCENE] * 38)
        step.panel = range(8, 20)
        assert step.run().sections == ()

    @pytest.mark.parametrize("scale, moves", [(1, False), (RETRY_SCALE, True)])
    def test_the_names_are_read_at_the_size_the_credits_were_found_at(self, monkeypatch, scale: int, moves) -> None:
        # The larger frame boxes dark footage as tall text, which is no page of names.
        step = Step(monkeypatch, [SCENE] * 24 + [CARD] * 8, talk=0.0, before=0)
        step.text = (*TestShowsPages.CAPTION, (0, 20, 300, 130))
        result = step.run(dataclasses.replace(step.found(), scale=scale))
        assert step.scales == [scale]
        assert result.start_s == (DURATION_S - 8 if moves else step.start_s)

    def test_a_channels_logo_above_the_names_makes_no_page(self, monkeypatch: pytest.MonkeyPatch) -> None:
        logo = (280, 5, 310, 15)
        step = Step(monkeypatch, [SCENE] * 24 + [CARD] * 8, talk=0.0, before=0)
        step.text = (logo, *TestShowsPages.CAPTION)
        assert step.run() == step.found()
        assert step.run(dataclasses.replace(step.found(), overlays=(logo,))).start_s == DURATION_S - 8

    def test_the_seconds_before_the_names_are_read_only_for_a_quiet_scene(self, monkeypatch) -> None:
        quiet, spoken = (Step(monkeypatch, [SCENE] * 24 + [CARD] * 8, talk=talk) for talk in (0.0, 1.0))
        before = (1268.0 - final_scene.BEFORE_S, final_scene.BEFORE_S - final_scene.BEFORE_GAP_S)
        monkeypatch.setattr(frames, "decode_rows", quiet._decode)
        monkeypatch.setattr(voice_analyze, "run", quiet._listen)
        assert quiet.run() == quiet.found() and quiet.decodes[-1] == before
        monkeypatch.setattr(frames, "decode_rows", spoken._decode)
        monkeypatch.setattr(voice_analyze, "run", spoken._listen)
        assert spoken.run().start_s == 1292.0 and before not in spoken.decodes

    @pytest.mark.parametrize("cards_s", [0, 2])
    def test_a_quiet_scene_to_the_end_keeps_its_credits(self, monkeypatch: pytest.MonkeyPatch, cards_s: int) -> None:
        # The picture alone can't tell a last scene from a documentary's closing montage there, so nothing goes on it.
        step = Step(monkeypatch, [SCENE] * 38 + [CARD] * cards_s, talk=0.0, before=0)
        assert step.run() == step.found()
        assert all(start_s >= step.start_s for start_s, _ in step.decodes)

    def test_a_silent_file_is_told_by_the_picture(self, monkeypatch: pytest.MonkeyPatch) -> None:
        step = Step(monkeypatch, [SCENE] * 24 + [CARD] * 8, before=0)
        step.voice_errors = {index: voice_analyze.VoiceNoDecoder("av3a") for index in (1, 2)}
        assert step.run().start_s == DURATION_S - 8

    def test_credits_on_cards_cost_one_short_decode(self, monkeypatch: pytest.MonkeyPatch) -> None:
        step = Step(monkeypatch, [CARD] * 40)
        assert step.run() == step.found()
        assert step.decodes == [(1260.0, final_scene.OPENING_S + 1)] and step.heard == []

    @pytest.mark.parametrize("cards_s", [0, 2])
    def test_a_scene_to_the_end_leaves_no_credits(self, monkeypatch: pytest.MonkeyPatch, cards_s: int) -> None:
        step = Step(monkeypatch, [SCENE] * 38 + [CARD] * cards_s)
        result = step.run()
        assert (result.start_s, result.end_s, result.sections) == (None, None, ())
        assert (result.scene_start_s, result.story_spans) == (None, ((step.start_s, DURATION_S),))

    @pytest.mark.parametrize("words", [(), ("協力", "Studio"), ("감독",)])
    def test_credits_over_an_ending_song_stay(self, monkeypatch: pytest.MonkeyPatch, words: tuple[str, ...]) -> None:
        # Singing is heard as talk (The Apothecary Diaries); credits nobody read the words of may be such an ending too.
        step = Step(monkeypatch, [SCENE] * 38)
        found = CreditsTextResult(step.start_s, None, (), (), (), sections=(Section(step.start_s, None, words),))
        assert step.run(found) == found

    @pytest.mark.parametrize("cards_s, start_s", [(4, 1262.0), (29, 1262.0), (30, 1292.0)])
    def test_an_ending_song_keeps_its_start_when_little_follows_it(self, monkeypatch, cards_s, start_s) -> None:
        # Jujutsu Kaisen: a minute of song, then 4 s of names on black. A drama's cards outlast its closing scene.
        step = Step(monkeypatch, [SCENE] * 30 + [CARD] * cards_s)
        monkeypatch.setattr(step, "start_s", 1262.0)
        end_s = 1262.0 + 30 + cards_s
        found = CreditsTextResult(1262.0, end_s, (), (), (), sections=(Section(1262.0, end_s, ("cast", "虎杖悠仁")),))
        assert step.run(found).start_s == start_s

    def test_a_quiet_ending_in_japanese_keeps_its_start(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Witch Hat Atelier: names over drawings that go on from card to card, then more names.
        step = Step(monkeypatch, [SCENE] * 24 + [CARD] * 40, talk=0.0, before=0)
        found = CreditsTextResult(
            step.start_s, None, (), (), (), sections=(Section(step.start_s, None, ("作画監督",)),)
        )
        assert step.run(found) == found

    def test_just_enough_left_after_the_scene_stays(self, monkeypatch: pytest.MonkeyPatch) -> None:
        step = Step(monkeypatch, [SCENE] * 30 + [CARD] * 3)
        assert step.run().start_s == DURATION_S - 3

    def test_music_to_the_end_keeps_the_credits(self, monkeypatch: pytest.MonkeyPatch) -> None:
        step = Step(monkeypatch, [SCENE] * 38, talk=0.2)
        assert step.run() == step.found()

    def test_story_read_as_credits_with_more_story_after_it_goes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        step = Step(monkeypatch, [SCENE] * 60)
        assert step.run(step.found(end_s=1290.0)).sections == ()
        assert step.heard == [(1, 50, 1240.0)]

    def test_story_before_the_real_credits_goes_and_leaves_them(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # The roll was found on signs in the story; the credits the words proved stand in for it.
        step = Step(monkeypatch, [SCENE] * 60 + [CARD] * 20)
        real = Section(1280.0, None, ("producer",))
        found = CreditsTextResult(1220.0, 1250.0, (), (), (), sections=(Section(1220.0, 1250.0, ("KEEP CLEAR",)), real))
        result = step.run(found)
        assert (result.start_s, result.end_s, result.sections) == (1280.0, None, (real,))

    def test_credits_too_short_to_hold_a_scene_are_not_read(self, monkeypatch: pytest.MonkeyPatch) -> None:
        step = Step(monkeypatch, [SCENE] * 5)
        assert step.run() == step.found() and step.decodes == []

    def test_an_answer_without_sections_moves_too(self, monkeypatch: pytest.MonkeyPatch) -> None:
        step = Step(monkeypatch, [SCENE] * 30 + [CARD] * 8)
        result = step.run(CreditsTextResult(1262.0, None, (), (), ()))
        assert (result.start_s, result.sections) == (1292.0, (Section(1292.0, None),))

    def test_nothing_found_stays_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        step = Step(monkeypatch, [SCENE] * 30 + [CARD] * 8)
        nothing = CreditsTextResult(None, None, (), (), ())
        assert step.run(nothing) == nothing and step.decodes == []

    def test_an_earlier_roll_keeps_its_start_when_only_the_last_section_moves(self, monkeypatch) -> None:
        step = Step(monkeypatch, [SCENE] * 30 + [CARD] * 8)
        roll = Section(1100.0, 1130.0, ("cast",))
        found = CreditsTextResult(1100.0, 1130.0, (), (), (), sections=(roll, Section(1262.0, None)))
        result = step.run(found)
        assert result.start_s == 1100.0 and result.sections == (roll, Section(1292.0, None))

    def test_an_earlier_roll_stays_and_the_last_section_goes_as_story(self, monkeypatch) -> None:
        step = Step(monkeypatch, [SCENE] * 38)
        roll = Section(1100.0, 1130.0, ("cast",))
        last = Section(1262.0, None, ("editor",))
        result = step.run(CreditsTextResult(1100.0, 1130.0, (), (), (), sections=(roll, last)))
        assert (result.start_s, result.sections, result.scene_start_s) == (1100.0, (roll,), None)
        assert result.story_spans == ((1262.0, DURATION_S),)

    def test_every_section_dropped_as_story_is_remembered(self, monkeypatch: pytest.MonkeyPatch) -> None:
        step = Step(monkeypatch, [SCENE] * 90)
        first = Section(1210.0, 1240.0, ("editor",))
        last = Section(1262.0, None, ("editor",))
        result = step.run(CreditsTextResult(1262.0, None, (), (), (), sections=(first, last)))
        assert result.story_spans == ((1210.0, 1240.0), (1262.0, DURATION_S))
        chapter = detector_due.story_chapter_evidence(result, 1_210_000, int(DURATION_S * 1000))
        assert chapter == (chapter_over_story(1_210_000, int(DURATION_S * 1000)),)

    def test_nothing_starts_once_the_time_is_up(self, monkeypatch: pytest.MonkeyPatch) -> None:
        step = Step(monkeypatch, [SCENE] * 38)
        monkeypatch.setattr(detector_scene, "FINAL_SCENE_TIMEOUT_S", 0.0)
        assert step.run() == step.found()
        assert step.decodes == [] and step.heard == []

    def test_a_track_without_a_decoder_leaves_the_next_one_to_tell(self, monkeypatch: pytest.MonkeyPatch) -> None:
        step = Step(monkeypatch, [SCENE] * 30 + [CARD] * 8)
        step.voice_errors[1] = voice_analyze.VoiceNoDecoder("av3a")
        assert step.run().start_s == 1292.0
        assert [index for index, *_ in step.heard] == [1, 2]

    def test_a_silent_or_unreadable_file_keeps_the_start(self, monkeypatch: pytest.MonkeyPatch) -> None:
        step = Step(monkeypatch, [SCENE] * 30 + [CARD] * 8)
        step.voice_errors = {index: voice_analyze.VoiceNoDecoder("av3a") for index in (1, 2)}
        assert step.run() == step.found()

    @pytest.mark.parametrize("error", [voice_analyze.VoiceError("no model"), voice_analyze.VoiceTimeout("slow")])
    def test_speech_that_cant_be_told_keeps_the_start(self, monkeypatch: pytest.MonkeyPatch, error: Exception) -> None:
        step = Step(monkeypatch, [SCENE] * 30 + [CARD] * 8)
        step.voice_errors[1] = error
        assert step.run() == step.found()

    def test_a_stuck_mount_is_asked_again_not_stored(self, monkeypatch: pytest.MonkeyPatch) -> None:
        step = Step(monkeypatch, [SCENE] * 30 + [CARD] * 8)

        def stuck(path: str, **_: Any) -> list[AudioStream]:
            raise ProbeStalledError("ffprobes are stuck")

        monkeypatch.setattr(detector_scene, "audio_streams", stuck)
        with pytest.raises(frames.ReadStalledError):
            step.run()

    def test_audio_streams_that_cant_be_listed_keep_the_start(self, monkeypatch: pytest.MonkeyPatch) -> None:
        step = Step(monkeypatch, [SCENE] * 30 + [CARD] * 8)

        def fail(path: str, **_: Any) -> list[AudioStream]:
            raise ProbeError("ffprobe failed")

        monkeypatch.setattr(detector_scene, "audio_streams", fail)
        assert step.run() == step.found()

    def test_a_slow_decode_keeps_the_start(self, monkeypatch: pytest.MonkeyPatch) -> None:
        step = Step(monkeypatch, [SCENE] * 38)
        step.decode_error = frames.DecodeTimeoutError("ran past its limit")
        assert step.run() == step.found()

    @pytest.mark.parametrize(
        "error", [frames.GpuDecodeError("exit 69"), frames.ReadStalledError("stuck"), frames.DecodeCancelledError("x")]
    )
    def test_a_gpu_failure_a_stall_and_a_cancel_are_the_files(self, monkeypatch, error: Exception) -> None:
        step = Step(monkeypatch, [SCENE] * 38)
        step.decode_error = error
        with pytest.raises(type(error)):
            step.run()

    def test_a_cancel_while_listening_is_the_jobs(self, monkeypatch: pytest.MonkeyPatch) -> None:
        step = Step(monkeypatch, [SCENE] * 30 + [CARD] * 8)
        step.voice_errors[1] = voice_analyze.VoiceCancelled("cancelled")
        with pytest.raises(frames.DecodeCancelledError):
            step.run()


class TestWhoIsAsked:
    @pytest.mark.parametrize("sections_fail", [False, True])
    @pytest.mark.parametrize("is_episode, asked", [(True, 1), (False, 0)])
    def test_only_episodes_are_checked(
        self, monkeypatch: pytest.MonkeyPatch, is_episode: bool, asked: int, sections_fail: bool
    ) -> None:
        found = CreditsTextResult(1262.0, None, (), (), (), sections=(Section(1262.0, None),))
        calls = []

        def check(path: str, answer: CreditsTextResult, **_: Any) -> CreditsTextResult:
            calls.append(answer)
            return answer

        told = []

        def sections(path: str, answer: CreditsTextResult, *, is_episode: bool, **_: Any) -> CreditsTextResult:
            told.append(is_episode)
            if sections_fail:
                raise frames.DecodeTimeoutError("ran past its limit")
            return answer

        monkeypatch.setattr(detector, "find_sections", sections)
        monkeypatch.setattr(detector, "past_prose", lambda path, answer, **_: answer)
        monkeypatch.setattr(detector, "with_server_sections", lambda path, answer, **_: answer)
        monkeypatch.setattr(detector, "read_on_sections", lambda path, answer, **_: answer)
        monkeypatch.setattr(detector, "the_roll", lambda path, read: found)
        monkeypatch.setattr(detector, "without_scenes", check)
        monkeypatch.setattr(frames, "container_start_s", lambda *_, **__: 0.0)
        monkeypatch.setattr(frames, "keyframe_thinning", lambda *_, **__: frames.KeyframeThinning())
        detector.find_credits(EPISODE, duration_ms=int(DURATION_S * 1000), is_episode=is_episode, ffmpeg="/ff",
                              detect_boxes=lambda planes: [], gpu=None, gpu_device_path=None,
                              read_text=lambda planes: [])  # fmt: skip
        assert len(calls) == asked and told == [is_episode]


class TestChapterOverStory:
    """What the rules are told of a credits chapter when the credits under it were left out."""

    STORY = CreditsTextResult(None, None, (), (), (), story_spans=((1262.0, 1290.0),))

    @pytest.mark.parametrize("chapter_ms, told", [(1_251_000, False), (1_252_000, True), (1_289_000, True),
                                                  (1_290_000, False), (None, False)])  # fmt: skip
    def test_only_a_chapter_on_the_story_is_told(self, chapter_ms: int | None, told: bool) -> None:
        answer = detector_due.story_chapter_evidence(self.STORY, chapter_ms, 1_300_000)
        assert answer == ((chapter_over_story(chapter_ms, 1_300_000),) if told else ())

    def test_nothing_found_for_another_reason_tells_nothing(self) -> None:
        nothing = CreditsTextResult(None, None, (), (), ())
        assert detector_due.story_chapter_evidence(nothing, 1_262_000, 1_300_000) == ()


class TestChapterOnTheScene:
    def _origin(self, chapter_s: float) -> str:
        result = CreditsTextResult(1292.0, None, (), (), (), scene_start_s=1262.0)
        return detector_due.chapter_origin(result, int(chapter_s * 1000))

    @pytest.mark.parametrize("chapter_s", [1255.0, 1262.0, 1280.0])
    def test_a_credits_chapter_over_the_scene_moves_to_its_end(self, chapter_s: float) -> None:
        assert self._origin(chapter_s) == chapter_hint(int(chapter_s * 1000), moves=True)

    @pytest.mark.parametrize("scene_start_s, to_ms", [(1262.0, None), (None, 1_264_000)])
    def test_a_chapter_before_the_scene_moves_past_it_too(self, scene_start_s: float | None, to_ms: int | None) -> None:
        # The first text after the chapter is the names over the scene; without a scene that is where it moves.
        rows = tuple((float(t), 1 if t >= 1264 else 0, 120.0, ()) for t in range(1200, 1292, 4))
        result = CreditsTextResult(1292.0, None, rows, (), (), scene_start_s=scene_start_s)
        assert detector_due.chapter_origin(result, 1_240_000) == chapter_hint(1_240_000, moves=True, to_ms=to_ms)

    def test_a_chapter_at_the_scenes_end_stays(self) -> None:
        assert self._origin(1292.0) == chapter_hint(1_292_000, moves=False)
