"""``find_credits``: which decodes it asks for and the credits it finds in the tail."""

# ruff: noqa: F811 - imported fixtures

from __future__ import annotations

import math
import threading

import pytest

from media_preview_generator.markers.credits import (
    detector,
    detector_due,
    detector_ends,
    detector_reads,
    frames,
    roll_rule,
)
from media_preview_generator.markers.credits.textdet_helper import (
    TextDetCancelledError,
    TextDetShuttingDownError,
    TextDetUnavailableError,
)
from media_preview_generator.subprocesses.freeze import Freeze
from tests.markers.credits.detector_helpers import (
    CARDS,
    DOWNLOAD,
    EPISODE,
    FINE,
    MOVIE,
    ROLL,
    START_TIME_S,
    STORY,
    Decodes,
    FileDecodes,
    count,
    find,
    probes,  # noqa: F401 - fixtures
    text,
)
from tests.markers.credits.helpers import captioned_tail, credits_start

SCENE = [(5900.0 + 2 * i, 0, 120.0, ()) for i in range(50)]  # 5900–5998 s: a scene after the roll


END = [(5897.0, 2, 12.0, CARDS), (5898.0, 2, 12.0, CARDS), (5899.0, 1, 12.0, CARDS[:1])] + [
    (float(t), 0, 120.0, ()) for t in range(5900, 5918)
]


# The two cards as the 640x360 reading boxes text too small for 320x180: 9 px tall in 320x180 pixels. CARDS are 21 px,
# text the 320x180 reading boxes, and the larger reading drops a box that tall it didn't (SMALL_TEXT_MAX_HEIGHT_PX).
SMALL_CARDS = ((40, 24, 128, 32), (41, 55, 130, 63))


def small(rows: list) -> list:
    """The rows with CARDS' boxes as the 640x360 reading's small-text boxes."""
    swap = dict(zip(CARDS, SMALL_CARDS, strict=True))
    return [(row[0], row[1], row[2], tuple(swap.get(box, box) for box in row[3])) for row in rows]


def boxed(rows: list) -> list:
    """The larger reading of rows the 320x180 reading counted without placing: each row's text boxed, so it is new."""
    return [(row[0], row[1], row[2], text(row[1])) for row in rows]


class TestFindCredits:
    @pytest.mark.parametrize(("gpu", "device"), [("NVIDIA", "cuda:0"), (None, None)], ids=["gpu", "cpu"])
    def test_a_file_without_a_roll_reads_its_tail_again_at_640x360_and_nothing_more(
        self, monkeypatch, probes, gpu, device
    ):
        # No answer at 320x180 may be a roll whose text is too small to box there (Accused (2020)), so the same tail
        # is read once more at twice the size. Nothing there either: no answer, the 320x180 reading kept, and no
        # refine window decoded. The file is probed once for both reads.
        decodes = Decodes(STORY, STORY)
        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        phases: list[str] = []
        result = find(gpu=gpu, gpu_device_path=device, phase=phases.append)
        assert (result.start_s, result.end_s, result.fine_rows, result.end_rows) == (None, None, (), ())
        assert (result.key_rows, result.scale, result.run_rows) == (tuple(STORY), 1, ())
        tail = {"path": MOVIE.canonical_path, "ffmpeg": "/ff", "start_s": 5100.0, "length_s": None,
                "keyframes_only": True, "fps": None, "gpu": gpu, "gpu_device_path": device, "detect_boxes": count,
                "cancel_check": None, "start_time_s": START_TIME_S, "download_format": DOWNLOAD, "keep_every": None, "drop_non_key": False,
                "scale": 1}  # fmt: skip
        assert decodes.calls == [tail, {**tail, "scale": 2}]
        assert phases == ["Reading the credits…"]
        assert probes == [{"path": MOVIE.canonical_path, "ffmpeg": "/ff", "cancel_check": None}]
        assert probes.thinning_calls == [{"path": MOVIE.canonical_path, "ffmpeg": "/ff", "cancel_check": None}]

    @pytest.mark.parametrize(("gpu", "device", "threads"), [("NVIDIA", "cuda:0", 3), (None, None, None)],
                             ids=["gpu", "cpu"])  # fmt: skip
    def test_the_pause_and_the_workers_threads_reach_every_decode_of_both_readings(
        self, monkeypatch, probes, gpu, device, threads
    ):
        # One freeze for the file's every decode, so the time it holds adds up across them (the look-back's limit).
        paused = threading.Event()
        decodes = Decodes(STORY + ROLL + SCENE, FINE, END)
        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        find(gpu=gpu, gpu_device_path=device, pause_check=paused.is_set, ffmpeg_threads=threads)
        # The tail, the refine window, the end window and the rest of the file read again at 640x360.
        assert [(call["start_s"], call["keyframes_only"], call["scale"]) for call in decodes.calls] == [
            (5100.0, True, 1), (5680.0, False, 1), (5897.0, False, 1), (5899.0, True, 2)
        ]  # fmt: skip
        freezes = {id(call["pause_check"]) for call in decodes.worker}
        assert len(freezes) == 1
        freeze = decodes.worker[0]["pause_check"]
        assert isinstance(freeze, Freeze) and not freeze()
        paused.set()
        assert freeze()
        assert {call["ffmpeg_threads"] for call in decodes.worker} == {threads}

    @pytest.mark.parametrize(("gpu", "device"), [("NVIDIA", "cuda:0"), (None, None)], ids=["gpu", "cpu"])
    def test_a_roll_too_small_to_box_at_320x180_is_found_at_640x360(self, monkeypatch, probes, gpu, device):
        # Accused (2020) S01E01: its credit cards box nothing at 320x180 and 4-11 boxes a frame at 640x360. The larger
        # read is the same tail through the same keyframe pass (an intra-only stride carried over), and every decode
        # of its answer -- the start's and the end's refine windows -- is read at its size too: at 320x180 they would
        # see no text and walk nowhere. Every decode downloads the stream's GPU surfaces in its own format.
        probes.thinning = frames.KeyframeThinning(48, False, "p010le")  # a 10-bit stream's GPU surfaces
        unboxed_roll = [(pts, 0, luma, ()) for pts, _, luma, _ in ROLL]
        decodes = Decodes(STORY + unboxed_roll + SCENE, STORY + small(ROLL) + SCENE, small(FINE), small(END))
        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        phases: list[str] = []
        result = find(gpu=gpu, gpu_device_path=device, phase=phases.append)
        assert (result.start_s, result.end_s, result.scale) == (5690.0, 5899.0, 2)
        assert (result.key_rows, result.fine_rows, result.end_rows) == (
            tuple(STORY + small(ROLL) + SCENE), tuple(small(FINE)), tuple(small(END))
        )  # fmt: skip
        tail = {"path": MOVIE.canonical_path, "ffmpeg": "/ff", "start_s": 5100.0, "length_s": None,
                "keyframes_only": True, "fps": None, "gpu": gpu, "gpu_device_path": device, "detect_boxes": count,
                "cancel_check": None, "start_time_s": START_TIME_S, "download_format": "p010le", "keep_every": 48, "drop_non_key": False}  # fmt: skip
        refine = {"path": MOVIE.canonical_path, "ffmpeg": "/ff", "keyframes_only": False, "fps": 1, "gpu": gpu,
                  "gpu_device_path": device, "detect_boxes": count, "cancel_check": None,
                  "start_time_s": START_TIME_S, "download_format": "p010le", "scale": 2}  # fmt: skip
        assert decodes.calls == [{**tail, "scale": 1}, {**tail, "scale": 2},
                                 {**refine, "start_s": 5680.0, "length_s": 21.0},
                                 {**refine, "start_s": 5897.0, "length_s": 21.0}]  # fmt: skip
        assert phases == ["Reading the credits…", "Refining the credits start…", "Finding where the credits end…"]
        assert (len(probes), len(probes.thinning_calls)) == (1, 1)

    def test_the_larger_read_steps_back_before_the_tail_at_its_own_size(self, monkeypatch, probes):
        # The roll the 640x360 read finds opens the tail, so the 120 s before the tail are read -- at 640x360, like
        # the tail they are joined to: a 320x180 step would box none of the roll's cards and stop the join.
        tail = [(870.0 + 2 * i, 3, 10.0, text(3)) for i in range(225)]
        before = [(750.0 + 2 * i, 0, 120.0, ()) for i in range(54)] + [
            (858.0 + 2 * i, 3, 10.0, text(3)) for i in range(7)
        ]
        fine = [(float(t), 0, 120.0, ()) for t in range(838, 858)] + [
            (float(t), 3, 10.0, text(3)) for t in range(858, 860)
        ]
        unboxed_tail = [(pts, 0, luma, ()) for pts, _, luma, _ in tail]
        decodes = Decodes(unboxed_tail, tail, before, fine)
        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        result = find(EPISODE, gpu="NVIDIA", gpu_device_path="cuda:0")
        keyframe_pass = {"path": EPISODE.canonical_path, "ffmpeg": "/ff", "keyframes_only": True, "fps": None,
                         "gpu": "NVIDIA", "gpu_device_path": "cuda:0", "detect_boxes": count, "cancel_check": None,
                         "start_time_s": START_TIME_S, "download_format": DOWNLOAD, "keep_every": None, "drop_non_key": False}  # fmt: skip
        assert decodes.calls[:3] == [{**keyframe_pass, "start_s": 870.0, "length_s": None, "scale": 1},
                                     {**keyframe_pass, "start_s": 870.0, "length_s": None, "scale": 2},
                                     {**keyframe_pass, "start_s": 750.0, "length_s": 120.0, "scale": 2}]  # fmt: skip
        assert (decodes.calls[3]["start_s"], decodes.calls[3]["length_s"], decodes.calls[3]["scale"]) == (
            838.0,
            21.0,
            2,
        )
        assert (result.start_s, result.end_s, result.scale) == (858.0, None, 2)

    def test_a_chapter_is_never_read_against_an_answer_that_found_nothing(self):
        # detect_credits_text reads the chapter only after a found start; a caller that didn't check gets told so.
        with pytest.raises(ValueError, match="found start"):
            detector_due.chapter_origin(detector_reads.CreditsTextResult(None, None, (), (), ()), 5_000_000)

    @pytest.mark.parametrize("scale", [1, 2], ids=["320x180", "640x360"])
    def test_only_the_320x180_reading_keeps_a_card_on_black(self, monkeypatch, probes, scale):
        # The card-on-black anchor reads dark keyframes after a card as its black ground. The 640x360 reading's rows
        # leave out the text 320x180 boxed, so there the rest of an epilogue card reads the same way (Accused (2020)
        # S05E01: kept, 27.5 s early). Every call that finds a start, the join before the tail included, reads at its
        # decode's size.
        tail = [(870.0 + 2 * i, 3, 10.0, text(3)) for i in range(225)]
        before = [(750.0 + 2 * i, 0, 120.0, ()) for i in range(54)] + [
            (858.0 + 2 * i, 3, 10.0, text(3)) for i in range(7)
        ]
        fine = [(float(t), 0, 120.0, ()) for t in range(838, 858)] + [
            (float(t), 3, 10.0, text(3)) for t in range(858, 860)
        ]
        unboxed_tail = [(pts, 0, luma, ()) for pts, _, luma, _ in tail]
        decodes = Decodes(tail, before, fine) if scale == 1 else Decodes(unboxed_tail, tail, before, fine)
        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        calls: list[tuple[str, bool, int]] = []

        def spy(name):
            real = getattr(roll_rule, name)

            def recorded(*args, **kwargs):
                calls.append((name, kwargs["black_reads"], decodes.calls[-1]["scale"]))
                return real(*args, **kwargs)

            return recorded

        for name in ("coarse_start", "joined_before"):
            monkeypatch.setattr(roll_rule, name, spy(name))
        result = find(EPISODE)
        assert (result.start_s, result.scale) == (858.0, scale)
        assert {name for name, _, read_at in calls if read_at == scale} == {"coarse_start", "joined_before"}
        assert all(black is (read_at == 1) for _, black, read_at in calls)

    @pytest.mark.parametrize(
        "error",
        [frames.GpuDecodeError("ffmpeg exited 1 decoding Movie (2020).mkv on the GPU"),
         frames.DecodeCancelledError("cancelled while decoding Movie (2020).mkv"),
         TextDetShuttingDownError("Text detection is shutting down"),
         frames.DecodeTimeoutError("decoding Movie (2020).mkv timed out after 600 s"),
         # A job cancelled while its 640x360 request waited for a CPU helper: the file wasn't read.
         TextDetCancelledError("cancelled")],
        ids=["gpu-failure", "cancel", "shutting-down", "timeout", "textdet-cancel"],
    )  # fmt: skip
    def test_a_gpu_failure_a_cancel_a_shutdown_or_a_timeout_in_the_larger_read_is_the_files(
        self, monkeypatch, probes, error
    ):
        # A GPU failure goes to the worker's CPU rerun, which reads both sizes on the CPU; a cancel is a cancel; the
        # app stopping mid-read (worker threads are daemons, so the pool closes under them) is no answer, as it is at
        # 320x180; and a timeout is a timeout like one at 320x180: a mount that stalled between the readings
        # is asked again in a day. Kept as "nothing found", the file would never be read at 640x360 again.
        decodes = Decodes(STORY, error)
        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        with pytest.raises(type(error)):
            find(gpu="NVIDIA", gpu_device_path="cuda:0")
        assert [call["scale"] for call in decodes.calls] == [1, 2]

    @pytest.mark.parametrize(
        "error",
        [frames.FrameDecodeError("ffmpeg wrote 3 timestamps for 4 frames of Movie (2020).mkv"),
         TextDetUnavailableError("the text detection helper didn't answer in 60 s")],
        ids=["decode-error", "text-detection"],
    )  # fmt: skip
    def test_any_other_failure_of_the_larger_read_stores_the_320x180_nothing_found(
        self, monkeypatch, probes, loguru_caplog, error
    ):
        # The 320x180 reading of the same tail has just completed, so a larger reading that can't be decoded or have
        # its text detected fails on its own account. Raised, it would store nothing and both readings would run and
        # fail again every day, forever; the file keeps "nothing found".
        decodes = Decodes(STORY, error)
        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        result = find(gpu="NVIDIA", gpu_device_path="cuda:0")
        assert result == detector_reads.CreditsTextResult(None, None, tuple(STORY), (), (), (), 1)
        assert [call["scale"] for call in decodes.calls] == [1, 2]
        assert 'Stored "nothing found" for the credits of Movie (2020).mkv: reading its tail at 640x360 failed' in (
            loguru_caplog.text
        )

    # A verdict card on black at 5600-5617 s (boxed at both sizes), story, then from 5700 s a roll over footage whose
    # names box only at 640x360: three small boxes a frame, to the end of the file. At 320x180 the card is the last run,
    # and more than 30 s of the file follows it, so the answer ends at 5617 s (Accused (2020) S05E02, S07E09 ...).
    VERDICT = (100, 80, 220, 96)
    NAMES = ((40, 140, 90, 148), (100, 140, 150, 148), (40, 152, 120, 160))

    def _verdict_then_roll(
        self, *, roll_at_640=True, fail=None, captions=False, roll_from=5700, fine_from=None, verdict_until=5618
    ):
        def row(t, scale, keyframe):
            if fail is not None and scale == 2:
                raise fail
            if fine_from is not None and t >= fine_from and scale == 2 and not keyframe:
                return (float(t), 3, 110.0, self.NAMES)
            if 5600 <= t < verdict_until:
                return (float(t), 1, 12.0, (self.VERDICT,))
            if captions and 5640 <= t < 5660:  # story captions, boxed at both sizes: text 320x180 already read
                return (float(t), 1, 110.0, ((60, 150, 260, 164),))
            if t >= roll_from and scale == 2 and roll_at_640:
                return (float(t), 3, 110.0, self.NAMES)
            return (float(t), 0, 110.0, ())

        return FileDecodes(row=row, first_s=5100, duration_s=6000)

    @pytest.mark.parametrize(("gpu", "device"), [("NVIDIA", "cuda:0"), (None, None)], ids=["gpu", "cpu"])
    def test_an_answer_that_ends_in_a_scene_has_the_rest_of_its_file_read_at_640x360(
        self, monkeypatch, probes, gpu, device
    ):
        # The roll that follows the scene is where the credits are: the rest of the file, from the answer's end, is
        # read again at 640x360, and its run is the answer, refined at that size. Nothing before the end is decoded
        # again, and the 320x180 reading's text stays out of the runs (the card is seen text).
        decodes = self._verdict_then_roll()
        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        result = find(gpu=gpu, gpu_device_path=device)
        assert (result.start_s, result.end_s, result.scale) == (5700.0, None, 2)
        assert decodes.passes() == [(5100.0, True, 1), (5580.0, False, 1), (5615.0, False, 1), (5617.0, True, 2),
                         (5680.0, False, 2)]  # fmt: skip
        # The keyframes before the end are the 320x180 reading's, the rest the 640x360 one's.
        assert [row[0] for row in result.key_rows] == [float(t) for t in range(5100, 6000, 2)]
        assert result.key_rows[250] == (5600.0, 1, 12.0, (self.VERDICT,))
        assert result.key_rows[300] == (5700.0, 3, 110.0, self.NAMES)
        assert result.run_rows[250] == (5600.0, 0, 12.0, ())  # the card: seen text

    @pytest.mark.parametrize(
        ("keep_every", "drop_non_key"),
        [(None, False), (None, True), (48, False), (48, True)],
        ids=["plain", "vp9", "intra-only", "vp9-intra-only"],
    )
    @pytest.mark.parametrize(
        ("verdict_until", "end_s"), [(5618, 5617.0), (5619, 5618.0)], ids=["end-between-keyframes", "end-on-a-keyframe"]
    )
    def test_the_rest_of_the_file_is_read_on_the_keyframes_the_320x180_reading_read(
        self, monkeypatch, probes, keep_every, drop_non_key, verdict_until, end_s
    ):
        # A stride counts packets from the seek: read from the answer's end, an intra-only stream's kept packets are
        # others than the 320x180 reading's (0 of 13 shared on a real all-I H.264), and the text the 320x180 reading
        # boxed would go unmatched. So a strided pass seeks where the tail's did, and its rows before the end are
        # dropped; any other pass decodes keyframes, whatever the seek, and starts at the end. A keyframe on the end
        # itself is the larger reading's (the 320x180 rows kept stop before it), and is neither lost nor doubled.
        probes.thinning = frames.KeyframeThinning(keep_every, drop_non_key, DOWNLOAD)
        decodes = self._verdict_then_roll(verdict_until=verdict_until)
        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        result = find()
        assert decodes.passes()[3] == (5100.0 if keep_every else end_s, True, 2)
        assert (result.start_s, result.scale) == (5700.0, 2)
        assert [row[0] for row in result.key_rows] == [float(t) for t in range(5100, 6000, 2)]  # each keyframe once
        assert result.key_rows[250] == (5600.0, 1, 12.0, (self.VERDICT,))  # the 320x180 reading's
        assert result.key_rows[300] == (5700.0, 3, 110.0, self.NAMES)  # the 640x360 one's

    def test_an_answer_that_ends_in_a_scene_stays_when_640x360_finds_nothing_after_it(self, monkeypatch, probes):
        decodes = self._verdict_then_roll(roll_at_640=False)
        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        result = find()
        assert (result.start_s, result.end_s, result.scale) == (5600.0, 5617.0, 1)
        assert decodes.passes()[-1] == (5617.0, True, 2)  # read, and nothing refined at that size

    def test_a_roll_that_starts_where_the_answer_ends_is_the_answer(self, monkeypatch, probes):
        # The names follow the card at once: the "scene" 320x180 saw after it was the roll it couldn't box. The roll is
        # the credits, the card before it is not (Accused (2020) S07E09's plea card, one of the epilogue shapes), and
        # the card is seen text, so the larger reading's start doesn't walk back onto it.
        decodes = self._verdict_then_roll(roll_from=5618)
        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        result = find()
        assert (result.start_s, result.end_s, result.scale) == (5618.0, None, 2)
        assert decodes.passes()[3] == (5617.0, True, 2)

    def test_a_larger_start_that_walks_back_past_the_answers_end_keeps_the_answer(self, monkeypatch, probes):
        # The names show in the 1 fps frames from 5610 s, under the card, so the larger reading's start walks back from
        # its first keyframe (5618 s) to 5610 s -- before the 320x180 answer's end. That run doesn't begin after the
        # scene the answer ended on, so it is no roll after it: the answer stays.
        decodes = self._verdict_then_roll(roll_from=5618, fine_from=5610)
        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        result = find()
        assert (result.start_s, result.end_s, result.scale) == (5600.0, 5617.0, 1)
        assert decodes.passes()[3:] == [(5617.0, True, 2), (5598.0, False, 2)]  # read, refined, and not kept

    def test_seen_text_in_the_scene_after_an_answer_makes_no_run_at_640x360(self, monkeypatch, probes):
        # Captions boxed at both sizes in the scene: the 320x180 reading read them and found no roll there, so they
        # don't start the larger reading's run either; the roll only 640x360 shows does.
        decodes = self._verdict_then_roll(captions=True)
        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        result = find()
        assert (result.start_s, result.scale) == (5700.0, 2)

    # After the verdict card's answer (5600-5617 s), a roll over footage from 5700 to 5720 s. Its titles box at 320x180
    # as blocks on its first 12 s and one block after: lit frames with three boxes are credit frames, but 12 s is no
    # run. At 640x360 the titles box as lines inside those blocks, and the names under them box only there.
    TITLE_BLOCKS = ((40, 120, 140, 140), (160, 120, 260, 140), (100, 145, 220, 165))
    TITLE_LINES = ((42, 122, 138, 130), (42, 131, 138, 139), (162, 122, 258, 130), (102, 147, 218, 155))
    NAME_LINES = ((42, 150, 98, 158), (162, 150, 218, 158))
    EPILOGUE_320, EPILOGUE_640 = (60, 80, 260, 100), (64, 82, 256, 97)

    def _half_boxed_roll(self, *, epilogue: bool = False):
        # With ``epilogue``, a card on black at 5680-5684 s and a roll 320x180 boxes nothing of.
        def row(t, scale, keyframe=True):
            if 5600 <= t < 5618:
                return (float(t), 1, 12.0, (self.VERDICT,))
            if epilogue and 5680 <= t <= 5684:  # a card on black, boxed at both sizes
                card = self.EPILOGUE_640 if scale == 2 else self.EPILOGUE_320
                return (float(t), 1, 12.0, (card,))
            if 5700 <= t <= 5720 and scale == 2:
                boxes = (*self.TITLE_LINES, *self.NAME_LINES)
                return (float(t), len(boxes), 110.0, boxes)
            if 5700 <= t <= 5712 and not epilogue:
                return (float(t), 3, 110.0, self.TITLE_BLOCKS)
            if 5714 <= t <= 5720 and not epilogue:
                return (float(t), 1, 110.0, self.TITLE_BLOCKS[:1])
            return (float(t), 0, 110.0, ())

        return FileDecodes(row=row, first_s=5100, duration_s=6000)

    def test_a_roll_the_320x180_reading_half_boxed_after_the_answers_end_is_read_whole(self, monkeypatch, probes):
        # I Survived a Serial Killer S01E04: the roll after the scene is a frame short of a 15 s run at 320x180, so
        # story before it is the last run, 92 s early, and ends in a scene. Its frames at 640x360 hold its titles, lines
        # inside the blocks 320x180 boxed, and names only the larger frame boxes. Without the titles as seen text, two
        # names are no lit credit frame, no run, and the early answer stayed. After the answer's end a frame showing
        # text only the larger frame boxes is read whole: the roll is the answer.
        decodes = self._half_boxed_roll()
        assert (
            roll_rule.coarse_start([decodes.row(t, 1) for t in range(5100, 6000, 2)]).pts_s == 5600.0
        )  # no roll at 320x180
        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        result = find()
        assert (result.start_s, result.end_s, result.scale) == (5700.0, 5720.0, 2)
        assert decodes.passes()[3:] == [(5617.0, True, 2), (5680.0, False, 2), (5719.0, False, 2)]
        assert result.run_rows[300] == (5700.0, 6, 110.0, (*self.TITLE_LINES, *self.NAME_LINES))  # read whole
        assert result.run_rows[250] == (5600.0, 0, 12.0, ())  # the answer's own card: seen text

    def test_a_card_after_the_answers_end_the_320x180_reading_boxed_all_of_stays_seen_text(self, monkeypatch, probes):
        # Accused (2020) S04E05 and S07E02: an epilogue card on black after the answer's end, 16-20 s before a roll
        # only 640x360 boxes, and boxed whole at 320x180 (a lone card: no run there). Read as text at 640x360, the 24 s
        # join glues it onto the roll: 25.5 and 17.5 s early. A frame holding no text only the larger frame boxes
        # stays without the text 320x180 boxed, so the start is the roll's.
        decodes = self._half_boxed_roll(epilogue=True)
        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        result = find()
        assert (result.start_s, result.scale) == (5700.0, 2)
        assert result.run_rows[290] == (5680.0, 0, 12.0, ())
        assert result.key_rows[290] == (5680.0, 1, 12.0, (self.EPILOGUE_640,))  # as decoded

    def test_an_answer_that_runs_to_the_end_of_the_file_is_not_read_again(self, monkeypatch, probes):
        # No scene after it: there is nowhere after the answer for a roll to be, and every answered file would pay for
        # the larger reading otherwise.
        decodes = Decodes(STORY + ROLL, FINE)
        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        result = find(duration_ms=5910000)
        assert (result.end_s, result.scale) == (None, 1)
        assert [call["scale"] for call in decodes.calls] == [1, 1]

    @pytest.mark.parametrize(
        "error",
        [frames.GpuDecodeError("ffmpeg exited 1 decoding Movie (2020).mkv on the GPU"),
         frames.DecodeCancelledError("cancelled while decoding Movie (2020).mkv"),
         TextDetShuttingDownError("Text detection is shutting down")],
        ids=["gpu-failure", "cancel", "shutting-down"],
    )  # fmt: skip
    def test_a_gpu_failure_a_cancel_or_a_shutdown_reading_after_an_answer_is_the_files(
        self, monkeypatch, probes, error
    ):
        decodes = self._verdict_then_roll(fail=error)
        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        with pytest.raises(type(error)):
            find(gpu="NVIDIA", gpu_device_path="cuda:0")
        assert decodes.passes()[-1] == (5617.0, True, 2)

    @pytest.mark.parametrize(
        "error",
        [frames.DecodeTimeoutError("decoding Movie (2020).mkv timed out after 600 s"),
         frames.FrameDecodeError("ffmpeg wrote 3 timestamps for 4 frames of Movie (2020).mkv"),
         TextDetUnavailableError("the text detection helper didn't answer in 60 s")],
        ids=["timeout", "decode-error", "text-detection"],
    )  # fmt: skip
    def test_any_other_failure_reading_after_an_answer_keeps_the_answer(
        self, monkeypatch, probes, loguru_caplog, error
    ):
        decodes = self._verdict_then_roll(fail=error)
        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        result = find(gpu="NVIDIA", gpu_device_path="cuda:0")
        assert (result.start_s, result.end_s, result.scale) == (5600.0, 5617.0, 1)
        assert (
            "Kept the 320x180 answer for the credits of Movie (2020).mkv: reading the rest of its file at 640x360 failed"
            in loguru_caplog.text
        )

    # I Survived a Serial Killer S01E14: court footage over the last minute before the roll, whose date line, logo
    # and caption only 640x360 boxes (4-10 px tall): four small boxes a lit frame, on and off. A keyframe without text,
    # then the roll, a dozen names a frame. 320x180 boxes none of it.
    COURT = ((30, 19, 86, 29), (247, 145, 266, 154), (282, 163, 308, 171), (0, 173, 26, 179))
    BUG = (280, 8, 312, 24)
    NAMES_640 = tuple((40 + 90 * (n % 3), 115 + 9 * (n // 3), 110 + 90 * (n % 3), 122 + 9 * (n // 3)) for n in range(9))

    def _court_then_roll(self, scale: int, t: int, keyframe: bool = True, bug: bool = False) -> tuple:
        row = self._court_then_roll_without_bug(scale, t)
        if bug and keyframe and t % 4 == 0 and t < 5720:  # a logo over busy footage, boxed every other keyframe
            return (row[0], row[1] + 1, row[2], (*row[3], self.BUG))
        return row

    def _court_then_roll_without_bug(self, scale: int, t: int) -> tuple:
        if scale == 1 or t < 5640 or t >= 5720:
            return (float(t), 0, 110.0, ())
        if t < 5700:
            court = self.COURT if (t // 2) % 5 else self.COURT[:1]  # on and off with the shots
            return (float(t), len(court), 100.0, court)
        if t < 5702:
            return (float(t), 0, 118.0, ())  # the cut to the roll's footage
        return (float(t), len(self.NAMES_640), 120.0, self.NAMES_640)

    def test_small_print_on_story_before_a_roll_only_640x360_reads_is_not_its_start(self, monkeypatch, probes):
        # Read as credit frames, the court footage's frames join the roll over the 24 s join: 62 s early. Its text
        # isn't across the story before the run, so it is no overlay. At 640x360 the roll starts on its first dense
        # frame, and walks back over keyframes with text only as far as the cut: the start is the roll's.
        def row(t, scale, keyframe):
            return self._court_then_roll(scale, t, keyframe)

        decodes = FileDecodes(row=row, first_s=5100, duration_s=6000)

        at_640 = [self._court_then_roll(2, t) for t in range(5100, 6000, 2)]
        assert roll_rule.coarse_start(at_640).pts_s == 5642.0 and roll_rule.overlay_boxes(at_640) == ()
        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        result = find()
        assert (result.start_s, result.scale) == (5702.0, 2)
        assert decodes.passes()[2] == (5682.0, False, 2)  # refined before the roll, not before the court footage

    def test_a_channel_bug_on_the_cut_before_the_roll_doesnt_carry_the_start_back(self, monkeypatch, probes):
        # The same file under a channel logo boxed at both sizes on every other keyframe, the cut in front of the roll
        # included. The walk back from the roll's first dense frame reads what each keyframe shows without the
        # overlays: with the logo counted, the cut shows text and the start walks back onto the court footage.
        def row(t, scale, keyframe):
            return self._court_then_roll(scale, t, keyframe, bug=True)

        decodes = FileDecodes(row=row, first_s=5100, duration_s=6000)

        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        result = find()
        assert (result.start_s, result.scale, result.overlays) == (5702.0, 2, (self.BUG,))
        assert result.key_rows[300] == (5700.0, 1, 118.0, (self.BUG,))  # the cut, as decoded

    def test_the_320x180_reading_keeps_its_start_on_sparse_text(self, monkeypatch, probes):
        # The same frames boxed at 320x180, the roll running to the end of the file: the dense start is the larger
        # reading's alone, where small print is read, and the 320x180 reading starts on the court footage as before.
        at_320 = [self._court_then_roll(2, t) for t in range(5100, 5720, 2)]
        at_320 += [(float(t), len(self.NAMES_640), 120.0, self.NAMES_640) for t in range(5720, 6000, 2)]
        fine = [(float(t), 0, 110.0, ()) for t in range(5622, 5640)] + [
            (float(t), 4, 100.0, self.COURT) for t in range(5640, 5644)
        ]  # fmt: skip
        decodes = Decodes(at_320, fine)
        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        result = find()
        assert (result.start_s, result.end_s, result.scale) == (5640.0, None, 1)
        assert [call["scale"] for call in decodes.calls] == [1, 1]

    def test_text_the_320x180_reading_boxed_makes_no_run_in_the_larger_reading(self, monkeypatch, probes):
        # A Season to Remember (2024), decoded on the CPU: an interview's lower third (a name, a station) over lit
        # story. At 320x180 it boxes as two lines: a lit frame's two boxes are no credit frame, so no run. At 640x360
        # its words box apart, three or more on every frame from 5604 s to 5640 s: a 36 s run of rows as decoded, which
        # answered 347 s before the credits. Only two of those frames, 36 s apart, hold text the 320x180 reading didn't
        # box. The larger reading is for text too small to box at 320x180, so its runs are found on that text alone,
        # and two frames too far apart to join are no run: no answer.
        name_320, station_320 = (40, 140, 140, 160), (40, 118, 100, 136)
        seen_640 = ((42, 142, 90, 152), (95, 142, 138, 152), (42, 120, 98, 132))  # inside the two 320x180 lines
        new_640 = ((160, 142, 200, 152), (205, 142, 240, 152), (160, 120, 230, 132))
        lower_third = range(5604, 5644, 4)

        def row(t, scale, keyframe):
            if t not in lower_third:
                return (float(t), 0, 120.0, ())
            if scale == 1:
                return (float(t), 2, 110.0, (name_320, station_320))
            boxes = (*seen_640, *new_640) if t in (5604, 5640) else seen_640
            return (float(t), len(boxes), 110.0, boxes)

        decodes = FileDecodes(row=row, first_s=5100, duration_s=6000)

        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        result = find()
        assert (result.start_s, result.scale) == (None, 1)
        assert decodes.passes() == [(5100.0, True, 1), (5100.0, True, 2)]  # no refine window at either size

    def test_text_the_320x180_reading_already_boxed_is_not_read_again_at_640x360(self, monkeypatch, probes):
        # Accused (2020) S02E03: an epilogue card on black ("The day before Brian must report to jail...") 22 s before
        # the roll, lit story between. At 320x180 the card is boxed and the roll isn't: no run. At 640x360 both are,
        # and the 24 s join glues the card onto the roll, a start 14 s of story early. The card was read at 320x180
        # already; the larger reading is for text too small to box there, so the card's boxes don't count in it and
        # the start is the roll's.
        epilogue_320, epilogue_640 = (100, 80, 220, 96), (104, 82, 216, 94)
        story = [(5100.0 + 2 * i, 0, 120.0, ()) for i in range(288)]  # 5100-5674 s
        gap = [(5680.0 + 2 * i, 0, 120.0, ()) for i in range(10)]  # 5680-5698 s: lit story without text
        unboxed_roll = [(pts, 0, luma, ()) for pts, _, luma, _ in ROLL]
        at_320 = story + [(5676.0, 1, 5.0, (epilogue_320,)), (5678.0, 1, 5.0, (epilogue_320,))] + gap + unboxed_roll
        at_640 = story + [(5676.0, 1, 5.0, (epilogue_640,)), (5678.0, 1, 5.0, (epilogue_640,))] + gap + small(ROLL)
        assert roll_rule.coarse_start(at_320) is None
        assert roll_rule.coarse_start(at_640).pts_s == 5676.0  # the card, read as decoded
        decodes = Decodes(at_320, at_640, small(FINE))
        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        result = find(duration_ms=5910000)
        assert (decodes.calls[2]["start_s"], decodes.calls[2]["length_s"]) == (5680.0, 21.0)  # refined at the roll
        assert (result.start_s, result.end_s, result.scale) == (5690.0, None, 2)
        assert result.key_rows == tuple(at_640)  # handed back as decoded, the card's boxes included
        # ... and beside them the rows the roll rule found the run on, without the card.
        assert result.run_rows[288:290] == ((5676.0, 0, 5.0, ()), (5678.0, 0, 5.0, ()))
        assert result.run_rows[300:] == tuple(small(ROLL))

    def test_a_bug_boxed_at_both_sizes_is_still_the_larger_readings_overlay(self, monkeypatch, probes):
        # A channel bug boxed on every keyframe at both sizes, a dark story scene under it before the roll, and roll
        # names only 640x360 boxes. The bug is text the 320x180 reading already read, but it is gathered as an overlay
        # from the 640x360 rows as decoded: gathered from the rows without the 320x180 text it would have no sightings,
        # the 1 fps rows would keep it, and the refine would walk the start back over the dark scene, 20 s early.
        # The bug is boxed on every other lit keyframe (a logo over busy footage), so text isn't on screen all through
        # the story, and on every frame of the dark scene.
        bug = (280, 10, 310, 24)
        names = ((120, 60, 200, 64), (120, 80, 200, 84))

        def row(t: float, larger: bool) -> tuple:
            boxes = (bug,) if t >= 5670 or t % 4 == 0 else ()
            boxes += names if larger and t >= 5700 else ()
            return (t, len(boxes), 10.0 if t >= 5700 else 20.0 if t >= 5670 else 120.0, boxes)

        def decode(path, *, start_s, length_s, keyframes_only, scale, **kwargs):
            if keyframes_only:
                return [row(5100.0 + 2 * i, scale == 2) for i in range(400)]
            return [row(float(t), scale == 2) for t in range(int(start_s), int(start_s + length_s) + 1)]

        monkeypatch.setattr(detector.frames, "decode_rows", decode)
        result = find(duration_ms=5910000)
        assert (result.start_s, result.scale, result.overlays) == (5700.0, 2, (bug,))

    def test_the_larger_reading_judges_text_all_through_on_its_rows_as_decoded(self, monkeypatch, probes):
        # A running timecode boxed at both sizes and a lower third only 640x360 boxes from 5700 s. As decoded, the
        # larger reading has text all through the story, so there is no answer, exactly as at 320x180: the share is
        # counted on the rows as decoded at either size, never on the text the smaller reading missed alone.
        timecode = (130, 160, 190, 170)
        lower_third = ((40, 20, 80, 26), (90, 20, 120, 26), (40, 30, 100, 36))
        at_320 = [(5100.0 + 2 * i, 1, 120.0, (timecode,)) for i in range(450)]
        at_640 = [(t, 1 + 3 * (t >= 5700), luma, (timecode, *(lower_third if t >= 5700 else ())))
                  for t, _, luma, _ in at_320]  # fmt: skip
        coarse = roll_rule.coarse_start(at_640)
        assert coarse.pts_s == 5700.0 and roll_rule.text_all_through(at_640, coarse)
        decodes = Decodes(at_320, at_640)
        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        result = find()
        assert (result.start_s, result.fine_rows) == (None, ())
        assert [call["scale"] for call in decodes.calls] == [1, 2]

    @pytest.mark.parametrize(("story_every", "start"), [(2, None), (3, 1080.0)])
    def test_a_captioned_storys_own_captions_are_no_answer(self, monkeypatch, probes, story_every, start):
        # The variety show: captions on half the story's keyframes, and a run of
        # three-box captions the 24 s join chains over 60 s of text-free story before the dark cards. No refine window
        # is decoded, and the tail is read again at 640x360, which finds no text the 320x180 reading didn't box. With
        # captions on a third of the story the same run keeps its answer (credits over the closing footage).
        tail = [(t - 130.0, *rest) for t, *rest in captioned_tail(story_every, 60)]  # 870-1317 s of a 1320 s episode
        decodes = Decodes(tail, [])
        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        result = find(EPISODE)
        assert (result.start_s, result.end_s, result.scale) == (start, None, 1)
        assert [(call["scale"], call["keyframes_only"]) for call in decodes.calls] == (
            [(1, True), (2, True)] if start is None else [(1, True), (1, False)]
        )

    def test_a_run_the_larger_frame_makes_of_boxes_too_tall_for_small_text_is_no_answer(self, monkeypatch, probes):
        # Frankenstein: The Anatomy Lesson (2025), a making-of: at 640x360 the model boxes dark set footage as text --
        # blobs 30-110 px tall in 320x180 pixels, no line of text too small for 320x180 -- on keyframe after keyframe,
        # and a camera monitor's readout (small text) twice in the middle. Read as text, the blobs make a 40 s run
        # and the readout its two credit frames: an answer 400 s before the credits. Text the 320x180 reading can't
        # box is at most SMALL_TEXT_MAX_HEIGHT_PX tall there; taller boxes it didn't find are not text, and are
        # dropped from the larger reading's rows as decoded, so they make no run: no answer, as at 320x180.
        blob = (166, 24, 237, 104)
        readout = ((21, 139, 63, 150), (87, 134, 139, 146), (65, 48, 87, 58))
        dark_set = [(5600.0 + 2 * i, 1, 25.0, (blob,)) for i in range(21)]  # 5600-5640 s
        dark_set = [(t, 3, 40.0, readout) if t in (5620.0, 5622.0) else row for t, *_, row in
                    ((row[0], row) for row in dark_set)]  # fmt: skip
        story = [(5100.0 + 2 * i, 0, 120.0, ()) for i in range(250)]  # 5100-5598 s
        after = [(5642.0 + 2 * i, 0, 120.0, ()) for i in range(179)]  # 5642-5998 s: story to the end
        at_320 = story + [(t, 0, luma, ()) for t, _, luma, _ in dark_set] + after
        at_640 = story + dark_set + after
        assert roll_rule.coarse_start(at_640).pts_s == 5600.0  # the blobs, read as text
        decodes = Decodes(at_320, at_640)
        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        result = find()
        assert (result.start_s, result.fine_rows, result.scale) == (None, (), 1)
        assert [call["scale"] for call in decodes.calls] == [1, 2]

    def test_boxes_too_tall_for_small_text_dont_start_the_roll_early_in_any_window(self, monkeypatch, probes):
        # Lisa Ann Walter: It Was an Accident (2026): a dark audience before the roll, which the 640x360 model boxes as
        # 45-110 px blobs on its keyframes and 1 fps frames. Dark frames need one box to be credit frames, so read as
        # text they join the roll and the refine walks back over them: a start 12 s early, on the audience. Dropped
        # from every window of the larger reading, the start is the roll's.
        blob = (156, 31, 258, 137)
        audience = [(5680.0 + 2 * i, 1, 25.0, (blob,)) for i in range(10)]  # 5680-5698 s, dark, blobs
        at_320 = STORY + [(t, 0, luma, ()) for t, _, luma, _ in audience + ROLL]
        at_640 = STORY + audience + small(ROLL)
        fine = [(float(t), 1, 25.0, (blob,)) for t in range(5680, 5700)]
        fine += [(float(t), 2, 12.0, SMALL_CARDS) for t in range(5700, 5702)]
        decodes = Decodes(at_320, at_640, fine)
        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        result = find(duration_ms=5910000)
        assert (decodes.calls[2]["start_s"], decodes.calls[2]["scale"]) == (5680.0, 2)
        assert (result.start_s, result.scale) == (5700.0, 2)
        assert all(row[1] == 0 for row in result.fine_rows if row[0] < 5700)  # the audience's blobs dropped there too

    def test_every_window_of_the_larger_reading_is_read_without_boxes_too_tall_for_small_text(
        self, monkeypatch, probes
    ):
        # The roll opens the tail at 640x360, so a step before the tail is read, and a scene follows it, so the end
        # window is read too. Every one of those decodes gives a blob beside the names; every row the result carries
        # -- the joined keyframes, the start's window and the end's -- is without it.
        blob = (156, 31, 258, 137)

        def row(t, scale, keyframe):
            if t < 858 or t >= 1100:  # lit story before the roll, a lit scene after it
                return (float(t), 0, 120.0, ())
            elif scale == 2:
                return (float(t), 3, 10.0, (*SMALL_CARDS, blob))
            else:
                return (float(t), 0, 10.0, ())

        decodes = FileDecodes(row=row, first_s=800, duration_s=1320)
        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        result = find(EPISODE)
        assert (result.start_s, result.scale) == (858.0, 2)
        assert result.key_rows[0][0] == 800.0 and result.fine_rows and result.end_rows  # the step, both windows
        rows = result.key_rows + result.fine_rows + result.end_rows
        assert {box for row in rows for box in row[3]} == set(SMALL_CARDS)

    def test_a_tall_box_the_320x180_reading_boxed_is_kept_on_that_keyframe_only_not_on_a_1fps_frame_at_its_time(
        self, monkeypatch, probes
    ):
        # The 320x180 reading boxed the tall shape on the roll's first keyframe (910 s, 40 s into the tail) alone: one
        # frame, no run, no answer. The larger reading keeps it on that keyframe, which is matched to the 320x180 one
        # by its time. The start's 1 fps window has a frame at 910 s too, but 1 fps frames aren't matched to keyframes:
        # it goes there as on every other 1 fps frame, or one frame of the window would read differently from its
        # neighbours.
        blob = (156, 31, 258, 137)

        def row(t, scale, keyframe):
            if t < 910 or t >= 1100:
                return (float(t), 0, 120.0, ())
            elif scale == 2:
                return (float(t), 3, 10.0, (*SMALL_CARDS, blob))
            else:
                return (float(t), 1, 10.0, (blob,)) if t == 910 else (float(t), 0, 10.0, ())

        decodes = FileDecodes(row=row, first_s=800, duration_s=1320)
        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        result = find(EPISODE)
        assert (result.start_s, result.scale) == (910.0, 2)
        assert [row for row in result.key_rows if row[0] == 910.0] == [(910.0, 3, 10.0, (*SMALL_CARDS, blob))]
        assert [row for row in result.fine_rows if row[0] == 910.0] == [(910.0, 2, 10.0, SMALL_CARDS)]

    def test_a_tall_box_the_320x180_reading_boxed_too_still_counts_as_text_at_640x360(self, monkeypatch, probes):
        # A channel logo 20 px tall, boxed on every keyframe at both sizes: text all through the story, so no answer
        # at 320x180. It is text, not a blob, so the larger reading keeps it where the roll rule reads the rows as
        # decoded, and a lower third only 640x360 boxes from 5700 s gets no answer either. Dropped as too tall for small
        # text, the logo would leave the story blank and the lower third would answer.
        logo = (270, 8, 310, 27)
        lower_third = ((40, 20, 80, 26), (90, 20, 120, 26), (40, 30, 100, 36))
        at_320 = [(5100.0 + 2 * i, 1, 120.0, (logo,)) for i in range(450)]
        at_640 = [(t, 1 + 3 * (t >= 5700), luma, ((269, 9, 309, 26), *(lower_third if t >= 5700 else ())))
                  for t, _, luma, _ in at_320]  # fmt: skip
        decodes = Decodes(at_320, at_640)
        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        result = find()
        assert (result.start_s, result.fine_rows) == (None, ())
        assert [call["scale"] for call in decodes.calls] == [1, 2]

    def test_only_the_boxes_320x180_read_are_dropped_not_their_frames(self, monkeypatch, probes):
        # The roll's first card holds a title large enough to box at 320x180 and names only 640x360 boxes. The title's
        # box goes; the names keep the frame a credit frame, so the run still starts on it. Dropping whole frames
        # instead would start the run a keyframe late.
        title_320, title_640 = (38, 22, 131, 36), (40, 24, 128, 34)
        at_320 = STORY + [(5700.0, 1, 12.0, (title_320,))] + [(pts, 0, luma, ()) for pts, _, luma, _ in ROLL[1:]]
        at_640 = STORY + [(5700.0, 2, 12.0, (title_640, SMALL_CARDS[1]))] + small(ROLL[1:])
        decodes = Decodes(at_320, at_640, small(FINE))
        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        result = find(duration_ms=5910000)
        assert (decodes.calls[2]["start_s"], decodes.calls[2]["length_s"]) == (5680.0, 21.0)  # 5682 without 5700
        assert (result.start_s, result.scale) == (5690.0, 2)

    def test_a_step_before_the_tail_the_320x180_reading_read_but_didnt_join_is_seen_text_too(self, monkeypatch, probes):
        # At 320x180 the tail opens on a caption run on a night scene, so the 120 s before it are read; captions there
        # at 846-848 s are 32 s from the run over lit story, so that step isn't joined and there is no answer. At
        # 640x360 the roll's names box from the tail's first keyframe, 22 s from those captions. The captions were
        # read at 320x180 all the same, so they are seen text, and the join is judged on the same own text as the
        # start: the run starts on the tail's first keyframe, a join at the tail's edge is refused, and there is no
        # answer. Seen only from the rows the smaller reading joined -- or the join judged on the captions -- they would
        # start it at 846 s, on story.
        caption = (100, 150, 220, 160)
        tail_320 = [(870.0 + 2 * i, 0, 10.0, ()) for i in range(5)]  # 870-878 s: dark, nothing boxed
        tail_320 += [(880.0 + 2 * i, 1, 10.0, (caption,)) for i in range(10)]  # 880-898 s: the captions
        tail_320 += [(900.0 + 2 * i, 0, 10.0, ()) for i in range(210)]  # 900-1318 s: dark, the names unboxed
        tail_640 = [(t, n + 2, luma, (*boxes, *SMALL_CARDS)) for t, n, luma, boxes in tail_320]
        before = [(750.0 + 2 * i, 0, 120.0, ()) for i in range(48)]  # 750-844 s: lit story
        before += [(846.0, 1, 10.0, (caption,)), (848.0, 1, 10.0, (caption,))]
        before += [(850.0 + 2 * i, 0, 120.0, ()) for i in range(10)]  # 850-868 s: lit story
        fine = [(float(t), 0, 120.0, ()) for t in range(826, 850)] + [(846.0, 1, 10.0, (caption,))]
        decodes = Decodes(tail_320, before, tail_640, before, fine)
        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        result = find(EPISODE)
        assert [(call["start_s"], call["scale"]) for call in decodes.calls] == [
            (870.0, 1), (750.0, 1), (870.0, 2), (750.0, 2)
        ]  # fmt: skip
        assert (result.start_s, result.scale) == (None, 1)

    def test_a_roll_to_the_end_of_the_file_is_refined_before_it_and_left_open_ended(self, monkeypatch, probes):
        cancel = lambda: False  # noqa: E731
        decodes = Decodes(STORY + ROLL, FINE)
        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        phases: list[str] = []
        # The roll's last keyframe is at 5898 s and the file ends at 5910 s: no scene follows, no end decode.
        result = find(duration_ms=5910000, cancel_check=cancel, phase=phases.append)
        assert (result.start_s, result.end_s) == (credits_start(STORY + ROLL, FINE), None) == (5690.0, None)
        assert len(decodes.calls) == 2
        # Whole-dict equality, like the tail decode above: every kwarg the refine decode forwards is the detector's to
        # get right. Every decode gets the start time probed once in this run: a stale or defaulted one would put a
        # recording's refine rows tens of thousands of seconds out and silently drop the refinement.
        assert decodes.calls[1] == {"path": MOVIE.canonical_path, "ffmpeg": "/ff", "start_s": 5680.0,
                                    "length_s": 21.0, "keyframes_only": False, "fps": 1, "gpu": None,
                                    "gpu_device_path": None, "detect_boxes": count, "cancel_check": cancel,
                                    "start_time_s": START_TIME_S, "download_format": DOWNLOAD, "scale": 1}  # fmt: skip
        tail = decodes.calls[0]
        assert (tail["start_time_s"], tail["keep_every"], tail["drop_non_key"]) == (START_TIME_S, None, False)
        assert probes == [{"path": MOVIE.canonical_path, "ffmpeg": "/ff", "cancel_check": cancel}]
        assert probes.thinning_calls == [{"path": MOVIE.canonical_path, "ffmpeg": "/ff", "cancel_check": cancel}]
        assert phases == ["Reading the credits…", "Refining the credits start…"]

    def test_a_roll_to_the_last_frame_is_open_ended_when_the_sound_plays_on(self, monkeypatch, probes):
        # The Prom: the credits song plays 82 s past the last frame, and a skip to the last frame lands on no picture.
        decodes = Decodes(STORY + ROLL, FINE)
        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        result = find()
        assert (result.start_s, result.end_s) == (5690.0, None)
        assert len(decodes.calls) == 2

    def test_the_picture_ends_at_the_last_frame_only_when_the_file_runs_on_past_it(self):
        rows = [(t, 0, 0.0, ()) for t in (100.0, 102.0, 104.0)]
        assert detector_ends.picture_end_s(rows, 120.0) == 120.0  # 16 s on: a keyframe's reach of the end
        assert detector_ends.picture_end_s(rows, 140.0) == 104.0
        assert detector_ends.picture_end_s([], 140.0) == 140.0

    def test_a_scene_after_the_roll_is_read_for_where_the_credits_end(self, monkeypatch, probes):
        decodes = Decodes(STORY + ROLL + SCENE, FINE, END)
        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        phases: list[str] = []
        result = find(gpu="NVIDIA", gpu_device_path="cuda:0", phase=phases.append)
        assert (result.start_s, result.end_s, result.end_rows) == (5690.0, 5899.0, tuple(END))
        # Both refine decodes by whole-dict equality: they stay on the worker's GPU (a refine decode quietly dropped to
        # the CPU would raise FrameDecodeError instead of the GpuDecodeError the worker's CPU rerun needs), and all
        # three decodes read the one start time this run probed.
        gpu_kwargs = {"path": MOVIE.canonical_path, "ffmpeg": "/ff", "keyframes_only": False, "fps": 1,
                      "gpu": "NVIDIA", "gpu_device_path": "cuda:0", "detect_boxes": count, "cancel_check": None,
                      "start_time_s": START_TIME_S, "download_format": DOWNLOAD, "scale": 1}  # fmt: skip
        assert decodes.calls[1] == {**gpu_kwargs, "start_s": 5680.0, "length_s": 21.0}
        assert decodes.calls[2] == {**gpu_kwargs, "start_s": 5897.0, "length_s": 21.0}
        assert phases == ["Reading the credits…", "Refining the credits start…", "Finding where the credits end…"]
        assert len(probes) == 1

    def test_text_on_screen_all_through_the_tail_is_no_answer_and_nothing_more_is_decoded(self, monkeypatch, probes):
        # A running timecode on every keyframe (1 box on a lit frame), reading 3 boxes now and then after the first
        # 100 s: the roll rule finds a run 100 s into the tail, but every keyframe before it carries text, so there is
        # no roll and no refine window is decoded. It is read again at 640x360 like any tail without an answer --
        # Accused (2020) S03E04 is this shape at 320x180 over story captions, with a roll only the larger read boxes --
        # and reads the same there.
        timecode = [(5100.0 + 2 * i, 3 if i >= 50 and i % 5 == 0 else 1, 120.0, ()) for i in range(450)]
        decodes = Decodes(timecode, timecode)
        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        result = find()
        assert roll_rule.coarse_start(timecode).pts_s == 5200.0
        assert (result.start_s, result.end_s, result.fine_rows, result.end_rows) == (None, None, (), ())
        assert [(call["start_s"], call["keyframes_only"], call["scale"]) for call in decodes.calls] == [
            (5100.0, True, 1), (5100.0, True, 2)
        ]  # fmt: skip

    def test_the_end_window_is_read_around_the_rolls_last_card_when_scene_text_joined_the_run(
        self, monkeypatch, probes
    ):
        # A lit text frame in the scene, 12 s after the roll's last card, joins the run. The end window
        # is decoded from the roll's last card (5898 s) to 20 s past the scene's text (5910 s): whether there is an end
        # is decided from the latest credit keyframe exactly as before, and the skip then stops on the roll.
        glued = [
            (5900.0, 0, 120.0, ()),
            (5904.0, 0, 120.0, ()),
            (5910.0, 3, 120.0, ()),
            *[(5912.0 + 2 * i, 0, 120.0, ()) for i in range(40)],
        ]
        decodes = Decodes(STORY + ROLL + glued, FINE, END)
        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        result = find()
        coarse = roll_rule.coarse_start(STORY + ROLL + glued)
        assert roll_rule.coarse_end_s(STORY + ROLL + glued, coarse) == 5910.0
        assert (decodes.calls[2]["start_s"], decodes.calls[2]["length_s"]) == (5897.0, 5910.0 + 20.0 - 5897.0)
        assert result.end_s == 5899.0

    def test_the_decoded_windows_cover_everything_the_refinements_read(self, monkeypatch, probes):
        # The roll rule may read [coarse − REFINE_BEFORE_S, coarse + REFINE_AFTER_S] for the start and
        # [end − REFINE_END_BEFORE_S, end + REFINE_END_AFTER_S] for the end. With 1 fps credit frames everywhere that
        # was decoded and nowhere else, both walks reach the far edge of what the roll rule reads only if the decode
        # covered it.
        def decode(path, *, start_s, length_s, keyframes_only, **kwargs):
            if keyframes_only:
                return STORY + ROLL + SCENE
            return [(float(t), 2, 20.0, ()) for t in range(math.ceil(start_s), math.floor(start_s + length_s) + 1)]

        monkeypatch.setattr(detector.frames, "decode_rows", decode)
        result = find()
        coarse = roll_rule.coarse_start(STORY + ROLL + SCENE)
        # The start's walk runs to its window's floor, so one more window, one 24 s join long, is read before it --
        # once, never again.
        assert result.start_s == coarse.pts_s - roll_rule.REFINE_BEFORE_S - roll_rule.ROLL_RULE.gap_s
        assert result.end_s == roll_rule.coarse_end_s(STORY + ROLL + SCENE, coarse) + roll_rule.REFINE_END_AFTER_S

    @pytest.mark.parametrize(
        ("roll_from", "start", "windows"),
        [
            pytest.param(5690.0, 5690.0, 1, id="the roll starts inside the window: nothing more is read"),
            pytest.param(5662.0, 5662.0, 2, id="the roll reaches the floor: 24 s more are read"),
            pytest.param(5600.0, 5656.0, 2, id="more roll than that: the second window's floor, never a third"),
        ],
    )
    def test_a_walk_that_reaches_its_windows_floor_reads_one_join_further_back(
        self, monkeypatch, probes, roll_from, start, windows
    ):
        # 3 Women (1977): decode order put a keyframe 21 s into the roll first in its run, and the 1 fps walk ran to the
        # window's floor, 12 s after the first card. The one extra window covers the 24 s join the roll rule's start can
        # sit after the roll's first frame.
        fine_calls = []

        def decode(path, *, start_s, length_s, keyframes_only, **kwargs):
            if keyframes_only:
                return STORY + ROLL + SCENE
            fine_calls.append((start_s, length_s))
            return [
                (float(t), 2, 20.0, ()) if t >= roll_from else (float(t), 0, 120.0, ())
                for t in range(math.ceil(start_s), math.floor(start_s + length_s) + 1)
                if t <= 5701
            ]

        monkeypatch.setattr(detector.frames, "decode_rows", decode)
        result = find()
        assert result.start_s == start
        refine = [call for call in fine_calls if call[0] < 5700.0]
        assert refine[:windows] == [(5680.0, 21.0), (5656.0, 24.0)][:windows]
        assert len(refine) == windows
        seconds = [row[0] for row in result.fine_rows]
        assert seconds == sorted(set(seconds))  # the two windows share 5680 s: read once, in order

    @pytest.mark.parametrize(
        ("keep_every", "drop_non_key"), [(48, False), (None, True), (48, True)], ids=["intra-only", "vp9", "vp9-intra-only"]
    )  # fmt: skip
    @pytest.mark.parametrize(("gpu", "device"), [("NVIDIA", "cuda:0"), (None, None)], ids=["gpu", "cpu"])
    def test_only_the_keyframe_pass_is_thinned(self, monkeypatch, probes, keep_every, drop_non_key, gpu, device):
        # An intra-only stream's keyframe pass decodes one packet in the stride (one per 2 s, the spacing the roll rule
        # was measured at); a VP9 stream's drops the packets that aren't keyframes, as its decoder ignores -skip_frame.
        # The refine windows must see every frame and stay as they are: thinned, a 1 fps window of a 24 fps file would
        # keep one frame in 48 seconds, and a VP9 one only its keyframes. The answer ends in a scene, so the rest of the
        # file is read again at 640x360 -- a keyframe pass, thinned the same way, and seeking where the tail's pass did
        # when it keeps one packet in a stride (the stride counts from the seek).
        probes.thinning = frames.KeyframeThinning(keep_every, drop_non_key, DOWNLOAD)
        decodes = Decodes(STORY + ROLL + SCENE, FINE, END, STORY + ROLL + SCENE)
        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        result = find(gpu=gpu, gpu_device_path=device)
        assert (result.start_s, result.end_s) == (5690.0, 5899.0)
        assert decodes.calls[0] == {"path": MOVIE.canonical_path, "ffmpeg": "/ff", "start_s": 5100.0, "length_s": None,
                                    "keyframes_only": True, "fps": None, "gpu": gpu, "gpu_device_path": device,
                                    "detect_boxes": count, "cancel_check": None, "start_time_s": START_TIME_S, "download_format": DOWNLOAD,
                                    "keep_every": keep_every, "drop_non_key": drop_non_key, "scale": 1}  # fmt: skip
        refine = {"path": MOVIE.canonical_path, "ffmpeg": "/ff", "keyframes_only": False, "fps": 1, "gpu": gpu,
                  "gpu_device_path": device, "detect_boxes": count, "cancel_check": None, "start_time_s": START_TIME_S, "download_format": DOWNLOAD,
                  "scale": 1}  # fmt: skip
        assert decodes.calls[1:3] == [{**refine, "start_s": 5680.0, "length_s": 21.0},
                                      {**refine, "start_s": 5897.0, "length_s": 21.0}]  # fmt: skip
        assert decodes.calls[3:] == [{**decodes.calls[0], "start_s": 5100.0 if keep_every else 5899.0, "scale": 2}]
        assert probes.thinning_calls == [{"path": MOVIE.canonical_path, "ffmpeg": "/ff", "cancel_check": None}]

    def test_a_keyframe_pass_with_no_frames_is_no_roll_and_nothing_more_is_decoded(self, monkeypatch, probes):
        # A VP9 file whose container flags no packet in the tail as a keyframe: every packet is dropped before the
        # decoder and ffmpeg exits 0 with no frames (measured on 8.1.2). On the CPU that is a tail without a roll, like
        # any file without a keyframe in its tail; on the GPU run_decode calls it a GPU failure, so the worker's CPU
        # rerun reaches this (TestDetect.test_a_gpu_decode_failure_is_a_codec_error_for_the_workers_cpu_rerun).
        probes.thinning = frames.KeyframeThinning(None, True, DOWNLOAD)
        decodes = Decodes([])
        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        result = find()
        assert result == detector_reads.CreditsTextResult(None, None, (), (), ())
        assert len(decodes.calls) == 1 and decodes.calls[0]["drop_non_key"] is True

    def test_a_cancelled_job_is_not_probed_or_decoded(self, monkeypatch):
        monkeypatch.setattr(detector.frames, "probe_media", lambda path, **kwargs: pytest.fail("probed anyway"))
        monkeypatch.setattr(detector.frames, "decode_rows", lambda path, **kwargs: pytest.fail("decoded anyway"))
        with pytest.raises(frames.DecodeCancelledError, match="cancelled before decoding"):
            find(cancel_check=lambda: True)

    @pytest.mark.parametrize(
        ("path", "duration_ms", "is_episode", "tail_s", "start_s"),
        [
            (MOVIE.canonical_path, 6_000_000, False, None, 5100.0),  # Automatic: 900 s
            (MOVIE.canonical_path, 6_000_000, False, 1800.0, 4200.0),
            (MOVIE.canonical_path, 6_000_000, False, 300.0, 5700.0),
            (EPISODE.canonical_path, 1_320_000, True, None, 870.0),  # Automatic: 450 s
            (EPISODE.canonical_path, 1_320_000, True, 1200.0, 120.0),
            (EPISODE.canonical_path, 1_320_000, True, 300.0, 1020.0),
        ],
    )
    def test_the_tail_starts_tail_s_before_the_end_or_by_kind_when_none(
        self, monkeypatch, probes, path, duration_ms, is_episode, tail_s, start_s
    ):
        decodes = Decodes([])
        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        detector.find_credits(path, duration_ms=duration_ms, is_episode=is_episode, tail_s=tail_s, ffmpeg="/ff",
                              detect_boxes=count, gpu=None, gpu_device_path=None)  # fmt: skip
        assert decodes.calls[0]["start_s"] == start_s

    @pytest.mark.parametrize(
        "thinning",
        [
            frames.KeyframeThinning(None, False, "p010le"),
            frames.KeyframeThinning(48, False, DOWNLOAD),
            frames.KeyframeThinning(None, True, None),
        ],
    )
    def test_a_roll_the_tail_opens_on_is_read_from_before_the_tail(self, monkeypatch, probes, thinning):
        # An episode's 450 s tail starts at 870 s inside a roll that began at 858 s. The keyframes of the 120 s before
        # the tail are read through the same keyframe pass (an intra-only stride or VP9's packet drop included), the
        # rows the two windows share are kept once, and the roll rule runs on both: 108 s of story now precede the roll.
        probes.thinning = thinning
        tail = [(870.0 + 2 * i, 3, 10.0, ()) for i in range(225)]  # 870-1318 s, the roll to the end of the file
        before = [(750.0 + 2 * i, 0, 120.0, ()) for i in range(54)] + [(858.0 + 2 * i, 3, 10.0, ()) for i in range(7)]
        fine = [(float(t), 0, 120.0, ()) for t in range(838, 858)] + [(float(t), 3, 10.0, ()) for t in range(858, 860)]
        decodes = Decodes(tail, before, fine)
        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        result = find(EPISODE, gpu="NVIDIA", gpu_device_path="cuda:0")
        keyframe_pass = {"path": EPISODE.canonical_path, "ffmpeg": "/ff", "keyframes_only": True, "fps": None,
                         "gpu": "NVIDIA", "gpu_device_path": "cuda:0", "detect_boxes": count, "cancel_check": None,
                         "start_time_s": START_TIME_S, "download_format": thinning.download_format,
                         "keep_every": thinning.keep_every,
                         "drop_non_key": thinning.drop_non_key, "scale": 1}  # fmt: skip
        assert decodes.calls[0] == {**keyframe_pass, "start_s": 870.0, "length_s": None}
        assert decodes.calls[1] == {**keyframe_pass, "start_s": 750.0, "length_s": 120.0}
        assert result.key_rows == (*before[:-1], *tail)  # the 870 s row of the window before is the tail's own
        assert (decodes.calls[2]["start_s"], decodes.calls[2]["length_s"]) == (838.0, 21.0)
        assert (result.start_s, result.end_s) == (858.0, None)

    def test_a_bug_over_the_story_doesnt_start_the_roll_early(self, monkeypatch, probes):
        # The shape this rule is for: a channel logo boxed now and then over lit story, and on every
        # keyframe of the night scene that ends it. A dark frame needs one box, so read with the bug's boxes still in,
        # that scene is the roll's opening and starts 30 s of story early. The logo is in the same place right across
        # the story, so the logo isn't counted inside the run and the start lands on the roll's first card -- in the
        # keyframes and in the 1 fps rows, which are read without it too.
        bug = (4, 6, 46, 24)
        story = [
            (5100.0 + 2 * i, 1, 120.0, (bug,)) if i % 4 == 0 else (5100.0 + 2 * i, 0, 120.0, ()) for i in range(285)
        ]
        night = [
            (5670.0 + 2 * i, 1, 12.0, (bug,)) for i in range(15)
        ]  # 5670-5698 s: credit frames with the bug's boxes in
        roll = [(5700.0 + 2 * i, 3, 12.0, (*CARDS, bug)) for i in range(100)]
        fine = [(float(t), 1, 12.0, (bug,)) for t in range(5680, 5700)]
        fine += [(float(t), 3, 12.0, (*CARDS, bug)) for t in range(5700, 5702)]
        decodes = Decodes(story + night + roll, fine)
        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        result = find(duration_ms=5910000)
        rows = story + night + roll
        assert roll_rule.overlay_boxes(rows) == (bug,)
        assert roll_rule.coarse_start(rows).pts_s == 5670.0  # read with the bug's boxes still in
        assert result.start_s == 5700.0
        # The rows the result carries are the ones that were decoded, bug boxes and all; the overlays it read them
        # without ride along, because anything reading the rows back has to be handed them
        # (`detector_due.chapter_origin` drops the overlays from the rows again).
        assert (result.key_rows, result.fine_rows, result.end_rows) == (tuple(rows), tuple(fine), ())
        assert result.overlays == (bug,)
        assert [(c["start_s"], c["length_s"]) for c in decodes.calls] == [(5010.0, None), (5680.0, 21.0)]

    def test_the_end_window_is_read_and_walked_without_the_bug(self, monkeypatch, probes):
        # A dark scene after the roll, under the same channel bug: to the rows as they were decoded every one of its
        # frames is a credit frame (dark, one box), so the end would walk 19 s into the scene -- or, with a longer
        # scene, stop being an end at all and let the skip run to the end of the file. The end keyframe, the end
        # window and the 1 fps walk all read the run without the bug.
        bug = (4, 6, 46, 24)
        story = [
            (5100.0 + 2 * i, 1, 120.0, (bug,)) if i % 4 == 0 else (5100.0 + 2 * i, 0, 120.0, ()) for i in range(300)
        ]
        roll = [(5700.0 + 2 * i, 3, 12.0, (*CARDS, bug)) for i in range(35)]  # 5700-5768 s
        # ffmpeg's keyframe rows aren't always increasing. This one is the scene's first frame, emitted inside
        # the roll: a credit frame to the rows as they were decoded, and later than every card, so reading them would
        # put the run's latest credit frame 2 s into the scene and stretch the end window with it.
        roll.insert(30, (5770.0, 1, 12.0, (bug,)))
        scene = [(5772.0 + 2 * i, 1, 12.0, (bug,)) for i in range(59)]  # 5772-5888 s, dark, the bug its only text
        fine = [(float(t), 1, 120.0, (bug,)) for t in range(5680, 5700)]
        fine += [(float(t), 3, 12.0, (*CARDS, bug)) for t in range(5700, 5702)]
        end = [(float(t), 3, 12.0, (*CARDS, bug)) for t in range(5767, 5770)]
        end += [(float(t), 1, 12.0, (bug,)) for t in range(5770, 5792)]
        decodes = Decodes(story + roll + scene, fine, end)
        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        result = find()
        rows = story + roll + scene
        without = roll_rule.without_overlays(rows, (bug,))
        coarse = roll_rule.coarse_start(rows, without=without)
        assert roll_rule.credits_end(without, coarse, end, 6000.0) == 5788.0  # reading the 1 fps rows as they are
        assert (result.start_s, result.end_s) == (5700.0, 5769.0)  # the roll's last 1 fps credit frame
        assert result.overlays == (bug,)  # the return path that carries an end keeps them too
        # The end window runs from the roll's last card to 20 s past it, not from the scene's last bug frame.
        assert (decodes.calls[2]["start_s"], decodes.calls[2]["length_s"]) == (5767.0, 21.0)

    def test_the_end_steps_back_over_scene_text_only_because_the_bug_is_gone(self, monkeypatch, probes):
        # The end step-back needs a lit keyframe with *no* text between the roll's last card and
        # the scene text the 24 s join glued on. Under a channel bug no keyframe ever reads zero boxes, so the step
        # back can only ever fire on the run read without it.
        bug = (4, 6, 46, 24)
        story = [
            (5100.0 + 2 * i, 1, 120.0, (bug,)) if i % 4 == 0 else (5100.0 + 2 * i, 0, 120.0, ()) for i in range(300)
        ]
        roll = [(5700.0 + 2 * i, 3, 12.0, (*CARDS, bug)) for i in range(21)]  # 5700-5740 s
        glued = [(5750.0, 1, 120.0, (bug,)), (5760.0, 4, 120.0, (*CARDS, CARDS[0], bug))]  # scene, then its text
        glued += [(5770.0 + 2 * i, 1, 120.0, (bug,)) for i in range(60)]
        fine = [(float(t), 1, 120.0, (bug,)) for t in range(5680, 5700)]
        fine += [(float(t), 3, 12.0, (*CARDS, bug)) for t in range(5700, 5702)]
        end = [(float(t), 3, 12.0, (*CARDS, bug)) for t in range(5739, 5742)]
        end += [(float(t), 1, 120.0, (bug,)) for t in range(5742, 5781)]
        decodes = Decodes(story + roll + glued, fine, end)
        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        result = find()
        rows = story + roll + glued
        coarse = roll_rule.coarse_start(rows, without=roll_rule.without_overlays(rows, (bug,)))
        assert roll_rule.end_keyframe_s(rows, coarse) == 5760.0  # reading the run as it was decoded: no step back
        assert (decodes.calls[2]["start_s"], decodes.calls[2]["length_s"]) == (5739.0, 5760.0 + 20.0 - 5739.0)
        assert (result.start_s, result.end_s) == (5700.0, 5741.0)  # the skip stops on the roll, not in the scene

    def test_the_run_is_the_one_the_decoded_rows_give_not_the_suppressed_ones(self, monkeypatch, probes):
        # A night scene under the bug after the roll. Read with the bug's boxes in, it is the answer. It stays the run
        # the rows as decoded give, finds no credit frame of its own in it, and answers nothing. Dropping the bug's
        # boxes *before* the runs are found would hand the answer to the earlier roll instead -- on Mayday S11E11 that
        # moved a wrong answer 209 s earlier, onto story.
        bug = (4, 6, 46, 24)
        lit = lambda t, i: (t, 1, 120.0, (bug,)) if i % 4 == 0 else (t, 0, 120.0, ())  # noqa: E731
        rows = [lit(5100.0 + 2 * i, i) for i in range(150)]
        rows += [(5400.0 + 2 * i, 2, 12.0, CARDS) for i in range(50)]  # a roll, with no bug on it
        rows += [lit(5500.0 + 2 * i, i) for i in range(100)]
        rows += [(5700.0 + 2 * i, 1, 12.0, (bug,)) for i in range(20)]  # the night scene the bug makes a run of
        decodes = Decodes(rows)
        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        result = find()
        assert roll_rule.overlay_boxes(rows) == (bug,)
        assert roll_rule.coarse_start(rows).pts_s == 5700.0  # read with the bug's boxes still in
        without = roll_rule.without_overlays(rows, (bug,))
        assert roll_rule.coarse_start(without).pts_s == 5400.0  # what suppressing before the runs would answer
        assert (result.start_s, result.fine_rows) == (None, ())
        assert result.overlays == (bug,)  # the no-answer return path keeps them as well
        assert [call["scale"] for call in decodes.calls] == [1, 2]  # the tail once at each size, nothing more

    def test_a_run_the_bug_leaves_too_short_asks_the_decoded_rows_for_the_runs(self, monkeypatch, probes):
        # The run starts 16 s into the tail, so opens_on_the_run is asked; without the bug it holds two credit frames
        # 4 s apart, which is no run at all. Everything that looks for the runs reads the rows as they were decoded --
        # asking opens_on_the_run for the suppressed ones is a ValueError on the empty run list.
        bug = (4, 6, 46, 24)
        tail = [(870.0 + 2 * i, 1, 120.0, (bug,)) if i % 2 == 0 else (870.0 + 2 * i, 0, 120.0, ()) for i in range(8)]
        tail += [(886.0 + 2 * i, 1, 12.0, (bug,)) for i in range(16)]  # 886-916 s under the bug
        tail = [(row[0], 2, 12.0, (bug, CARDS[0])) if row[0] in (890.0, 894.0) else row for row in tail]
        tail += [(918.0 + 2 * i, 0, 120.0, ()) for i in range(200)]
        decodes = Decodes(tail)
        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        without = roll_rule.without_overlays(tail, roll_rule.overlay_boxes(tail))
        coarse = roll_rule.coarse_start(tail, without=without)
        assert roll_rule.overlay_boxes(tail) == (bug,) and roll_rule.credit_runs(without) == []
        assert coarse.pts_s == 890.0  # two frames left: a start, but no run
        with pytest.raises(ValueError, match="hold no run"):
            roll_rule.opens_on_the_run(without, coarse)  # what asking the suppressed rows for the runs would do
        assert roll_rule.opens_on_the_run(tail, coarse) is False  # story came first: nothing before the tail is read
        result = find(EPISODE)
        # 20 s of tail before the run is under the 30 s floor, so there is no answer and no refine window either.
        assert (result.start_s, result.fine_rows) == (None, ())
        assert [call["scale"] for call in decodes.calls] == [1, 2]  # the tail once at each size, nothing more

    def test_a_roll_that_began_before_the_tail_keeps_the_tails_overlays(self, monkeypatch, probes):
        # The tail opens on a roll under the channel bug, so the 120 s before it are read. The tail holds under 30 s
        # of story, so it has no overlay of its own; the bug is boxed on the story the join just decoded, and the
        # overlays are not re-gathered from it -- a roll that began before the tail is exactly the shape that must not
        # be read as its own overlay. The answer is the roll's first card, as it is without the bug.
        bug = (4, 6, 46, 24)
        tail = [(870.0 + 2 * i, 4, 10.0, (*CARDS, CARDS[0], bug)) for i in range(225)]  # the roll to the end
        before = [
            (750.0 + 2 * i, 1, 120.0, (bug,)) if i % 4 == 0 else (750.0 + 2 * i, 0, 120.0, ()) for i in range(54)
        ]  # 750-856 s of story, the bug boxed on one keyframe in four
        before += [(858.0 + 2 * i, 4, 10.0, (*CARDS, CARDS[0], bug)) for i in range(7)]
        fine = [(float(t), 1, 120.0, (bug,)) if t % 4 == 0 else (float(t), 0, 120.0, ()) for t in range(838, 858)]
        fine += [(float(t), 4, 10.0, (*CARDS, CARDS[0], bug)) for t in range(858, 860)]
        decodes = Decodes(tail, before, fine)
        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        result = find(EPISODE)
        assert roll_rule.overlay_boxes(tail) == ()  # the tail's own story is 0 rows
        assert roll_rule.overlay_boxes([*before[:-1], *tail]) == (bug,)  # re-gathering would call the roll's bug one
        assert (result.start_s, result.end_s) == (858.0, None)
        assert result.key_rows == (*before[:-1], *tail)
        assert result.overlays == ()  # the tail's own, which is none here -- not the joined rows' (bug,)
        assert [c["start_s"] for c in decodes.calls] == [870.0, 750.0, 838.0]

    def test_the_joined_rows_are_read_with_the_tails_own_overlays(self, monkeypatch, probes):
        # The one shape where the tail both takes the join and holds an overlay: four keyframes emitted after the
        # whole roll yet timestamped before its earliest frame, so they fall in the story `overlay_boxes` takes by
        # time while `opens_on_the_run`'s darkness check reads decode order. Nothing measured reorders that far, but
        # the branch has to apply the tail's overlays to the joined rows, not read them as they were decoded.
        bug = (4, 6, 46, 24)
        tail = [(870.0 + 2 * i, 4, 10.0, (*CARDS, CARDS[0], bug)) for i in range(225)]
        tail += [(t, 1, 120.0, (bug,)) for t in (862.0, 864.0, 866.5, 868.5)]
        before = [(750.0 + 2 * i, 0, 12.0, ()) for i in range(21)]
        before += [(792.0 + 2 * i, 1, 12.0, (bug,)) if i % 4 == 0 else (792.0 + 2 * i, 0, 12.0, ()) for i in range(33)]
        before += [(858.0 + 2 * i, 4, 10.0, (*CARDS, CARDS[0], bug)) for i in range(7)]
        fine = [(float(t), 0, 12.0, ()) for t in range(838, 858)]
        fine += [(float(t), 4, 10.0, (*CARDS, CARDS[0], bug)) for t in range(858, 860)]
        decodes = Decodes(tail, before, fine)
        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        assert roll_rule.overlay_boxes(tail) == (bug,)
        result = find(EPISODE)
        joined = [*(row for row in before if row[0] < 862.0), *tail]
        assert roll_rule.coarse_start(joined).pts_s == 792.0  # reading the joined rows as they were decoded
        assert result.start_s == 858.0
        assert result.overlays == (bug,)  # the tail's own, carried onto the joined rows

    def test_the_window_before_the_tail_is_judged_without_the_bug_too(self, monkeypatch, probes):
        # The overlays' two halves, at the join. The tail holds an overlay of its own, and the window the join decodes
        # is lit story carrying nothing but that same bug -- in the roll's band, on every keyframe. Read as decoded,
        # `joined_before` walks the start out of the tail and into that story, so the join is kept and the answer is
        # 108 s early. The tail's overlays are passed down, so the walk has nothing to step onto, the run stays inside
        # the tail, and the join is refused: the tail is judged alone and there is no answer.
        bug = (65, 160, 105, 175)  # a lower-third, in the cards' own band
        tail = [(870.0 + 2 * i, 3, 10.0, (*CARDS, bug)) for i in range(225)]
        tail += [(t, 1, 120.0, (bug,)) for t in (862.0, 864.0, 866.5, 868.5)]
        before = [(750.0 + 2 * i, 1, 120.0, (bug,)) for i in range(56)]  # 750-860 s of story under the bug
        decodes = Decodes(tail, before)
        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        overlays = roll_rule.overlay_boxes(tail)
        assert overlays == (bug,)
        joined = [*(row for row in before if row[0] < 862.0), *tail]
        assert roll_rule.joined_before(before, tail) is not None  # what reading the joined rows as decoded would do
        assert roll_rule.coarse_start(joined).pts_s == 750.0  # the walk crossed the whole window on the bug
        assert roll_rule.joined_before(before, tail, overlays=overlays) is None
        result = find(EPISODE)
        assert (result.start_s, result.end_s) == (None, None)
        assert result.key_rows == tuple(tail)

    def test_a_run_after_story_in_the_tails_first_30_s_reads_nothing_before_the_tail(self, monkeypatch, probes):
        # Story, then a 24 s run of captions 28 s into the tail, then story (a broadcast episode's CPU decode): story
        # came first, so nothing before the tail is read and the run is too close to the tail's start to answer.
        tail = [(870.0 + 2 * i, 0, 120.0, ()) for i in range(14)] + [(898.0 + 2 * i, 2, 10.0, ()) for i in range(13)]
        tail += [(924.0 + 2 * i, 0, 120.0, ()) for i in range(170)]
        decodes = Decodes(tail)
        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        result = find(EPISODE)
        assert roll_rule.coarse_start(tail).pts_s == 898.0
        assert (result.start_s, result.end_s) == (None, None)
        assert [call["scale"] for call in decodes.calls] == [1, 2]  # the tail once at each size, nothing more

    def test_rows_before_the_tail_that_dont_carry_the_run_on_are_dropped(self, monkeypatch, probes):
        # Captions on a night scene 10 s into the tail: nothing lit before them, so the window before the tail is read,
        # but it is lit story: the run didn't begin before the tail, so it is judged on the tail alone -- no answer.
        tail = [(870.0 + 2 * i, 0, 22.0, ()) for i in range(5)] + [(880.0 + 2 * i, 1, 22.0, ()) for i in range(12)]
        tail += [(904.0 + 2 * i, 0, 120.0, ()) for i in range(200)]
        before = [(750.0 + 2 * i, 0, 120.0, ()) for i in range(60)]
        decodes = Decodes(tail, before, boxed(tail), boxed(before))
        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        result = find(EPISODE)
        assert (decodes.calls[1]["start_s"], decodes.calls[1]["length_s"]) == (750.0, 120.0)
        assert (result.start_s, result.end_s, result.key_rows) == (None, None, tuple(tail))
        assert [(call["start_s"], call["scale"]) for call in decodes.calls] == [(870.0, 1), (750.0, 1), (870.0, 2),
                                                                               (750.0, 2)]  # fmt: skip

    def test_a_tail_less_than_120_s_into_the_file_reads_from_its_start(self, monkeypatch, probes):
        # A 500 s episode: the tail starts at 50 s, so the window before it is the file's first 50 s. It holds no
        # keyframe, so ffmpeg gives the first one after it -- the tail's own first row, which the join drops.
        tail = [(50.0 + 2 * i, 3, 10.0, ()) for i in range(224)]
        decodes = Decodes(tail, tail[:1], boxed(tail), boxed(tail[:1]))
        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        result = find(EPISODE, duration_ms=500000)
        assert (decodes.calls[1]["start_s"], decodes.calls[1]["length_s"]) == (0.0, 50.0)
        assert (result.start_s, [call["scale"] for call in decodes.calls]) == (None, [1, 1, 2, 2])

    def test_a_roll_longer_than_the_rows_before_the_tail_too_gets_no_answer(self, monkeypatch, probes):
        # The window before the tail is the roll as well: the run still starts under 30 s after the first row read.
        # The 22 min episode's tail already starts before the last 25 % (990 s), so any start further back is one
        # the decision refuses, and no step after the first is read.
        tail = [(870.0 + 2 * i, 3, 10.0, ()) for i in range(225)]
        before = [(750.0 + 2 * i, 3, 10.0, ()) for i in range(60)]
        decodes = Decodes(tail, before, boxed(tail), boxed(before))
        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        result = find(EPISODE, earliest_start_s=990.0)
        assert (result.start_s, result.end_s, result.fine_rows) == (None, None, ())
        assert [(call["start_s"], call["scale"]) for call in decodes.calls] == [(870.0, 1), (750.0, 1), (870.0, 2),
                                                                               (750.0, 2)]  # fmt: skip

    def test_a_roll_less_than_30_s_into_the_tail_gets_no_answer(self, monkeypatch, probes):
        # A file shorter than its tail whose roll starts 10 s in. With under 30 s of the tail before the run, the roll
        # rule can't tell it from text on screen from the first frame (roll_rule.STORY_BEFORE_RUN_S), and the tail
        # starts at the start of the file, so there is nothing before it to read: no answer and no refine window.
        roll = [(10.0 + 2 * i, 2, 12.0, ()) for i in range(20)]
        decodes = Decodes(roll, [])
        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        result = detector.find_credits(
            "/m/short.mkv",
            duration_ms=50_000,
            is_episode=False,
            ffmpeg="/ff",
            detect_boxes=count,
            gpu=None,
            gpu_device_path=None,
        )
        assert roll_rule.coarse_start(roll).pts_s == 10.0
        assert (result.start_s, result.end_s) == (None, None)
        assert [call["scale"] for call in decodes.calls] == [1, 2]  # the tail once at each size, nothing more
