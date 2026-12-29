"""A short opening's frames read for the show's name: the decode, what counts as the name, and what season audio does
with the answer."""

from __future__ import annotations

import contextlib
import os
import zlib
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import numpy as np
import pytest

from media_preview_generator.marker_types import Candidate, FileIdentity, Marker, MarkerType, Source
from media_preview_generator.markers import intro_passes, pipeline_context
from media_preview_generator.markers.audio import gpu_decode, season, season_files, season_listed, title_text
from media_preview_generator.markers.audio.matcher import IntroSegment
from media_preview_generator.markers.credits import frames, textdet_helper
from media_preview_generator.markers.decide import (
    UNCONFIRMED_OPENING_REASON,
)
from media_preview_generator.markers.decide_model import (
    DecisionStatus,
    TypeDecision,
)
from media_preview_generator.markers.decision_rules import Rule
from media_preview_generator.media.ffprobe import (
    ProbeError,
    ProbeStalledError,
    ProbeTimeoutError,
    StreamStarts,
    ffprobe_path_for,
)
from media_preview_generator.nodes import remote_ops
from media_preview_generator.nodes.executor import Placement, placed_on
from tests.markers.audio.helpers import DUR, N_POINTS, SEASON_RAW, Audio, Plant, noise, saved_steps
from tests.markers.audio.season_helpers import episode_files, season_context
from tests.markers.fakes import ready_publisher
from tests.markers.pipeline_helpers import _run
from tests.markers.store_seeds import lock_marker, set_detector_run

PATH = "/tv/Top Gear (2002) {tvdb-1}/Season 32/Top Gear (2002) - S32E03 - Episode 3.mkv"


class TestReadOpening:
    def _read(self, monkeypatch, fail_on=(), **kwargs):
        calls = []

        def decode_rows(path, *, detect_boxes, gpu, **options):
            calls.append({"path": path, "gpu": gpu, **options})
            assert detect_boxes(np.zeros((2, 360, 640), dtype=np.uint8)) == [(), ()]
            if gpu in fail_on:
                raise frames.GpuDecodeError("no NVDEC")
            return [(4.0, 0, 0.0, ()), (4.5, 1, 0.0, ())]

        monkeypatch.setattr(frames, "decode_rows", decode_rows)
        if not isinstance(title_text.stream_starts, MagicMock):
            starts = StreamStarts(0.007, 0.0, pix_fmt="yuv420p10le")
            monkeypatch.setattr(title_text, "stream_starts", MagicMock(return_value=starts))
        self.pool = MagicMock()
        self.pool.read_text.side_effect = lambda planes, **_how: [["Top Gear"]] * len(planes)
        monkeypatch.setattr(textdet_helper, "get_textdet_pool", lambda: self.pool)
        words = title_text.read_opening(PATH, 14.5, ffmpeg="/ff", **{"gpu_worker": kwargs["gpu"] is not None, **kwargs})
        return words, calls

    def test_the_opening_and_2_s_past_it_are_read_twice_a_second(self, monkeypatch):
        read, (call,) = self._read(monkeypatch, gpu="NVIDIA", gpu_device_path="cuda:0", ffmpeg_threads=3)
        assert read == ([["Top Gear"]] * 2, [4.0, 4.5])  # the frames' own times: this video starts 4 s late
        assert call["start_time_s"] == 0.007
        assert (call["path"], call["ffmpeg"], call["start_s"], call["length_s"]) == (PATH, "/ff", 0.0, 16.5)
        assert (call["fps"], call["scale"], call["keyframes_only"]) == (2, 2, False)
        assert (call["gpu"], call["gpu_device_path"], call["ffmpeg_threads"]) == ("NVIDIA", "cuda:0", 3)

    def test_titles_after_a_scene_are_read_from_where_they_start(self, monkeypatch):
        _words, (call,) = self._read(monkeypatch, gpu=None, gpu_device_path=None, start_s=9.5)
        assert (call["start_s"], call["length_s"]) == (9.5, 7.0)

    def test_a_failed_gpu_decode_is_read_again_on_the_cpu(self, monkeypatch):
        told = []
        read, calls = self._read(
            monkeypatch, ("NVIDIA",), gpu="NVIDIA", gpu_device_path="cuda:0", ffmpeg_threads=3,
            fallback_callback=told.append,
        )  # fmt: skip
        assert [c["download_format"] for c in calls] == ["p010le"] * 2
        assert [(c["gpu"], c["gpu_device_path"], c["ffmpeg_threads"]) for c in calls] == [
            ("NVIDIA", "cuda:0", 3),
            (None, None, None),
        ]
        assert read.words == [["Top Gear"]] * 2  # not the failed decode's frames as well
        assert len(told) == 1 and "no NVDEC" in told[0]

    @pytest.mark.parametrize("gpu_worker", [True, False])
    def test_the_worker_and_its_device_reach_the_text_detection(self, monkeypatch, gpu_worker):
        how = {"gpu": "INTEL", "gpu_device_path": "/dev/dri/renderD128", "gpu_worker": gpu_worker}
        told, cancelled = MagicMock(), MagicMock(return_value=False)
        self._read(monkeypatch, **how, fallback_callback=told, cancel_check=cancelled)
        assert self.pool.read_text.call_args.kwargs == {**how, "on_cpu": told, "cancel_check": cancelled}

    def test_a_cpu_worker_has_nothing_to_fall_back_to(self, monkeypatch):
        with pytest.raises(frames.GpuDecodeError):
            self._read(monkeypatch, (None,), gpu=None, gpu_device_path=None)

    def test_a_gpu_that_cant_decode_is_warned_about_once_and_flags_the_worker_every_time(
        self, monkeypatch, loguru_caplog
    ):
        monkeypatch.setattr(gpu_decode, "_WARNED", set())
        told: list[str] = []
        for _file in range(2):
            self._read(monkeypatch, ("NVIDIA",), gpu="NVIDIA", gpu_device_path="cuda:0", fallback_callback=told.append)
        assert len(told) == 2
        logged = [(r.levelname, r.getMessage()) for r in loguru_caplog.records if "on the CPU" in r.getMessage()]
        assert [level for level, _message in logged] == ["WARNING", "DEBUG"]
        assert "NVIDIA cuda:0" in logged[0][1] and "no NVDEC" in logged[0][1]

    def test_times_count_from_the_containers_first_timestamp(self, monkeypatch):
        # A recording can start at 30000 s: counted from 0.0 its frames would be 30000 s out.
        probe = MagicMock(return_value=StreamStarts(30000.0, None))
        monkeypatch.setattr(title_text, "stream_starts", probe)
        _read, (call,) = self._read(monkeypatch, gpu=None, gpu_device_path=None)
        assert call["start_time_s"] == 30000.0
        assert probe.call_args == ((PATH,), {"ffprobe": ffprobe_path_for("/ff"), "timeout_s": frames.PROBE_TIMEOUT_S})

    @pytest.mark.parametrize(
        ("pix_fmt", "turned", "download_format"),
        [("yuv420p10le", False, "p010le"), ("yuv420p", False, "nv12"), ("yuv420p", True, None), (None, False, None)],
    )
    def test_the_gpu_picks_the_frames_before_they_are_copied_off_it(
        self, monkeypatch, pix_fmt, turned, download_format
    ):
        # Copying every 4K frame first made this read about 6 times slower on an Intel GPU.
        starts = StreamStarts(0.0, None, pix_fmt=pix_fmt, turned=turned)
        monkeypatch.setattr(title_text, "stream_starts", MagicMock(return_value=starts))
        _read, (call,) = self._read(monkeypatch, gpu="INTEL", gpu_device_path="/dev/dri/renderD128")
        assert call["download_format"] == download_format

    @pytest.mark.parametrize("error", [ProbeError, ProbeTimeoutError, ProbeStalledError])
    def test_a_file_that_cant_be_probed_is_read_the_plain_way_and_its_frames_counted(self, monkeypatch, error):
        monkeypatch.setattr(title_text, "stream_starts", MagicMock(side_effect=error("no probe")))
        read, (call,) = self._read(monkeypatch, gpu=None, gpu_device_path=None)
        assert read == ([["Top Gear"]] * 2, None)
        assert (call["start_time_s"], call["download_format"]) == (0.0, None)


class TestNameShownAt:
    def test_a_frames_own_time_is_used_when_the_read_gave_it(self):
        words = [[], ["Top Gear"]]
        assert title_text.name_shown_at(words, PATH, start_s=2.0).alone == [2.5]
        assert title_text.name_shown_at(words, PATH, start_s=2.0, times=[4.0, 4.5]).alone == [4.5]

    @pytest.mark.parametrize(
        ("words", "shown"),
        [
            ([[], ["TOP", "GEAR"], [], ["Top Gear"]], [0.5, 1.5]),
            ([["Top Gear"], ["BBC"]], [0.0]),
            ([["BBC", "Top Gear"], ["BBC One"], []], []),  # a channel's promo
            ([["TOP"], ["GEAR"]], []),  # never whole on one frame
            ([["NETFLIX"], ["A NETFLIX SERIES"]], []),
            ([], []),
        ],
    )
    def test_a_frame_must_show_the_name_and_nothing_else(self, words, shown):
        assert title_text.name_shown_at(words, PATH).alone == shown

    def test_a_name_beside_other_words_is_told_apart(self):
        words = [["BBC", "Top Gear"], ["Top Gear"], ["TOP", "GEAR", "Xtra"], ["Top Gear Xtra"]]
        assert title_text.name_shown_at(words, PATH)[:2] == ([0.5], [0.0])

    @pytest.mark.parametrize(
        ("card", "beside_others"),
        [
            (["resident", "alien", "created for television by"], [0.0]),
            (["starring", "resident", "alien"], [0.0]),
            (["resident", "someone", "alien"], []),
        ],
    )
    def test_a_long_name_may_take_two_lines_beside_a_credit(self, card, beside_others):
        path = "/tv/Resident Alien (2021)/Season 04/Resident Alien (2021) - S04E10 - The Human Condition.mkv"
        assert title_text.name_shown_at([card], path)[:2] == ([], beside_others)

    @pytest.mark.parametrize(
        ("show", "card"),
        [
            ("Hudson and Rex", ["HUDSON", "& REX"]),
            ("Hudson & Rex", ["HUDSON AND REX"]),
            ("Hudson & Rex", ["HUDSON & REX"]),
            ("Hudson and Rex", ["HUDSON", "AND REX"]),
        ],
    )
    def test_and_can_be_written_either_way(self, show, card):
        path = f"/tv/{show} (2019)/Season 01/{show} (2019) - S01E05 - School Ties.mkv"
        assert title_text.name_shown_at([card], path).alone == [0.0]

    def test_a_recaps_card_is_told(self):
        words = [[], ["PREVIOUSLY ON", "TOP GEAR"], ["TOP GEAR"], []]
        assert title_text.name_shown_at(words, PATH, start_s=10.0).recap == [10.5]

    @pytest.mark.parametrize(
        ("words", "shown"),
        [
            ([["BBC"], ["B BC"], ["BBC", "THREE"], *[["BBC"]] * 3, ["BBC", "TopGear"]], [3.0]),
            ([*[["BBC"]] * 5, ["BBC", "TopGear"]], []),  # up for under 3 seconds before the name
            ([*[["BBC", "TopGear"]] * 9], []),  # a promo's words stay as long as the name does
            ([["Top Gear"]] * 7, [i / 2 for i in range(7)]),  # the name itself is no mark
            ([*[["TOP"]] * 7, ["TOP", "GEAR"]], [3.5]),
        ],
    )
    def test_a_channels_mark_that_stays_on_screen_is_left_out(self, words, shown):
        assert title_text.name_shown_at(words, PATH).alone == shown

    @pytest.mark.parametrize(
        ("show", "card", "shown"),
        [
            ("Futurama", "EUTURAMA", True),
            ("Futurama", "EUTUBAMA", False),
            ("Futurama", "FUTURAM", False),
            ("Top Gear", "TOP CEAR", False),  # 7 letters: too short to know by the rest
        ],
    )
    def test_one_letter_of_a_long_name_may_be_misread(self, show, card, shown):
        path = f"/tv/{show}/Season 01/{show} - S01E01.mkv"
        assert bool(title_text.name_shown_at([[card]], path).alone) is shown

    @pytest.mark.parametrize(
        ("show", "card", "alone"),
        [
            ("A Real Bug's Life", ["bug's", "life"], True),  # the small "a Real" above it isn't read
            ("A Real Bug's Life", ["Real", "bugs"], True),
            ("A Real Bug's Life", ["life"], False),
            ("A Real Bug's Life", ["bug's", "life", "narrated by"], False),
            ("Top Gear", ["GEAR"], False),  # too short to know by the rest
            ("The Walking Dead World Beyond", ["THE WALKING DEAD"], False),  # another show's name
        ],
    )
    def test_a_card_with_most_of_a_long_name_is_the_shows(self, show, card, alone):
        path = f"/tv/{show}/Season 01/{show} - S01E01.mkv"
        shown = title_text.name_shown_at([card], path)
        assert (bool(shown.alone), shown.beside_others) == (alone, [])

    @pytest.mark.parametrize("recap", ["PREVIOUSLY ON", "Previously...", "Was bisher geschah"])
    def test_a_recaps_card_isnt_the_shows(self, recap):
        """Its smaller words can fade in after the name."""
        card = [["TOP GEAR"], [recap, "TOP GEAR"], [recap, "TOP GEAR"], ["TOP GEAR"]]
        shown = title_text.name_shown_at([*card, *[[]] * 6, ["TOP GEAR"]], PATH)
        assert shown[:2] == ([5.0], [])

    @pytest.mark.parametrize(
        ("name", "card", "shown"),
        [
            ("The Waldo Moment [Bluray-1080p]", ["THE WALDO", "MOMENT"], True),
            ("The Ghouls (1080p)", ["GHOULS", "Written by Someone"], True),
            ("The Ghouls", ["The"], False),
            ("And Maggie Makes Three", ["Maggie"], False),
            ("Episode 7", ["Episode 7"], False),
            ("Ramen", ["SANDCASTLE"], False),
        ],
    )
    def test_the_episodes_name_is_told_too(self, name, card, shown):
        path = f"/tv/Show/Season 02/Show - S02E03 - {name}.mkv"
        assert bool(title_text.name_shown_at([card], path).episode) is shown

    @pytest.mark.parametrize(
        ("file", "card", "shown"),
        [
            ("Black Mirror - S02E03 - The Waldo Moment Bluray-1080p", ["The Waldo Moment"], True),
            ("Black Mirror - S02E03 - The Waldo Moment WEBDL-1080p Proper", ["The Waldo Moment"], True),
            ("Black Mirror (2011) - s02e03 - The Waldo Moment", ["The Waldo Moment"], True),
            ("Black.Mirror.S02E03.The.Waldo.Moment.1080p.BluRay.x264-GRP", ["The Waldo Moment"], True),
            ("Black.Mirror.S02E01.Be.Right.Back.INTERNAL.HDTV.x264-GRP", ["Be Right Back"], True),
            ("black_mirror_s02e03_the_waldo_moment_720p", ["The Waldo Moment"], True),
            ("Black Mirror S02E03E04 The Waldo Moment {edition-x}", ["The Waldo Moment"], True),
            ("Show - S01E04 - The Web [WEBDL-1080p]", ["The Web"], True),
            ("Show - S01E04 - A Proper Gentleman HDTV-720p", ["A Proper Gentleman"], True),
            ("The.Simpsons.S06E13.And.Maggie.Makes.Three.1080p.WEB.h264-GRP", ["Maggie"], False),
            ("Show.S02E07.Episode.7.1080p.WEB.h264-GRP", ["Episode 7"], False),
            ("Black.Mirror.S02E03.1080p.BluRay.x264-GROUPNAME", ["BluRay"], False),
        ],
    )
    def test_the_episodes_name_is_told_however_the_file_is_named(self, file, card, shown):
        """Black Mirror S02E03 without brackets around its quality: the card was no longer most of the name."""
        path = f"/tv/Show/Season 02/{file}.mkv"
        assert bool(title_text.name_shown_at([card], path).episode) is shown

    RESIDENT = "/tv/The Resident (2018)/Season 05/The Resident (2018) - S05E12 - Now You See Me.mkv"
    SHOWS = ("911lonestar", "thecleaninglady", "lost", "resident", "theresident", "joemillionaire")

    @pytest.mark.parametrize(
        ("others", "alone"),
        [
            ([["9-1-1", "LONE STAR"], ["THE CLEANING LADY", "MONDAY"]], [5.0]),
            ([["9-1-1", "LONE STAR"], ["9-1-1 LONE STAR"]], [0.0, 0.5, 5.0]),
            ([["LOST"], ["THE CLEANING LADY"]], [0.0, 0.5, 5.0]),
            ([["RESIDENT"], ["THE CLEANING LADY"]], [0.0, 0.5, 1.0, 5.0]),
            ([["THE CLEANING LADY RETURNS"], ["9-1-1 LONE STAR TONIGHT"]], [0.0, 0.5, 5.0]),
        ],
        ids=["two-others", "one-other-twice", "an-everyday-word", "part-of-its-own-name", "longer-lines"],
    )
    def test_a_promo_that_names_other_shows_isnt_the_titles(self, others, alone):
        """FOX before The Resident S05E12."""
        words = [["THE RESIDENT"]] * 2 + others + [[]] * 6 + [["THE RESIDENT"]]
        assert title_text.name_shown_at(words, self.RESIDENT, other_shows=lambda: self.SHOWS).alone == alone

    def test_a_promo_long_after_the_title_card_leaves_the_card(self):
        words = [["THE RESIDENT"], *[[]] * 30, ["THE RESIDENT"], ["9-1-1 LONE STAR"], ["THE CLEANING LADY"]]
        assert title_text.name_shown_at(words, self.RESIDENT, other_shows=lambda: self.SHOWS).alone == [0.0]

    def test_its_names_beside_other_words_dont_count_either(self):
        words = [["THE RESIDENT", "TUESDAY"], ["9-1-1 LONE STAR", "MONDAY"], ["THE CLEANING LADY"]]
        shown = title_text.name_shown_at(words, self.RESIDENT, other_shows=lambda: self.SHOWS)
        assert shown[:2] == ([], [])

    def test_the_library_is_only_asked_when_the_shows_name_was_read(self):
        def other_shows():
            raise AssertionError

        assert title_text.name_shown_at([["9-1-1 LONE STAR"]], self.RESIDENT, other_shows=other_shows).alone == []

    def test_the_original_language_title_counts(self):
        words, path = [["LA CASA", "DE PAPEL"]], "/tv/Money Heist/Season 01/Money Heist - S01E01.mkv"
        assert title_text.name_shown_at(words, path).alone == []
        assert title_text.name_shown_at(words, path, "La casa de papel").alone == [0.0]


def _points(length_s: float):
    def points(path: str) -> np.ndarray:
        body = noise(zlib.crc32(os.path.basename(path).encode()), N_POINTS)
        Plant(77, 0.0, length_s).into(body, 0)
        return body

    return points


@pytest.fixture
def episodes(tmp_path):
    return episode_files(tmp_path, "Top Gear (2002)", *(f"S32E{e:02d}" for e in range(1, 5)))


def _publish(store, path, **kwargs):
    _run(season_context(store, path, **kwargs), path, {"plex-1": ready_publisher()}, stage="process")
    decision = store.get_decisions(store.get_file(path).id)[MarkerType.INTRO]
    return decision.status is DecisionStatus.DECIDED, decision.reason


def _opening(store, path) -> Candidate:
    (found,) = store.get_evidence(store.get_file(path).id)
    assert found.source is Source.SEASON_AUDIO
    return found


NAME, LOGO = (lambda _path: [[], ["TOP GEAR"]]), (lambda _path: [["BBC"], []])


class TestTheDetector:
    @pytest.mark.parametrize(
        ("words", "shown", "reason"), [(NAME, True, Rule.NAME_SHOWN.phrase), (LOGO, False, UNCONFIRMED_OPENING_REASON)]
    )
    def test_a_short_opening_counts_when_it_shows_the_shows_name(self, store, episodes, words, shown, reason):
        with Audio(points=_points(14.0), words=words) as audio:
            decided, why = _publish(store, episodes[0])
        assert decided is shown and why.startswith(reason)
        assert _opening(store, episodes[0]).shows_name is shown
        ((path, end_s, _how),) = audio.read
        assert path == episodes[0] and end_s == pytest.approx(14.0, abs=0.3)
        assert saved_steps(store, episodes[0]) == {"show_name"}

    def test_an_opening_long_enough_to_count_alone_isnt_read(self, store, episodes):
        with Audio(points=_points(24.0), words=LOGO) as audio:
            assert _publish(store, episodes[0]) == (True, "single source (season_audio)")
        assert audio.read == [] and _opening(store, episodes[0]).shows_name is None
        assert saved_steps(store, episodes[0]) == frozenset()

    @pytest.mark.parametrize(("force", "reads"), [(False, 1), (True, 2)])
    @pytest.mark.parametrize("words", [NAME, LOGO])
    def test_its_frames_are_read_once_but_for_a_re_detect(self, store, episodes, words, force, reads):
        with Audio(points=_points(14.0), words=words) as audio:
            first = _publish(store, episodes[0])
            season.detect_season_audio(store.get_file(episodes[0]), ctx=season_context(store, episodes[0], force=force))
            assert _publish(store, episodes[0]) == first
        assert len(audio.read) == reads

    @pytest.mark.parametrize(
        "error", [frames.DecodeTimeoutError("timed out"), textdet_helper.TextDetUnavailableError("no helper")]
    )
    def test_frames_that_cant_be_read_leave_it_unconfirmed_and_are_read_again_a_day_later(self, store, episodes, error):
        def unreadable(_path):
            raise error

        now = [datetime(2026, 12, 23, tzinfo=UTC)]
        with Audio(points=_points(14.0), words=unreadable) as audio:
            decided, why = _publish(store, episodes[0], now=lambda: now[0])
            assert not decided and why == UNCONFIRMED_OPENING_REASON
            assert _opening(store, episodes[0]).shows_name is None
            audio.words = NAME
            now[0] += timedelta(hours=23)
            assert _publish(store, episodes[0], now=lambda: now[0]) == (False, UNCONFIRMED_OPENING_REASON)
            assert len(audio.read) == 1
            now[0] += timedelta(hours=1)
            ctx = season_context(store, episodes[0], now=lambda: now[0])
            assert season.season_audio_needs_worker(store.get_file(episodes[0]), ctx) is True
            assert _publish(store, episodes[0], now=lambda: now[0])[0] is True
            now[0] += timedelta(days=30)
            later = season_context(store, episodes[0], now=lambda: now[0])
            assert season.season_audio_due(store.get_file(episodes[0]), later) is False
        assert len(audio.read) == 2

    def test_a_re_detect_that_cant_read_them_keeps_what_was_read_before(self, store, episodes):
        def unreadable(_path):
            raise frames.DecodeTimeoutError("timed out")

        with Audio(points=_points(14.0), words=NAME) as audio:
            before = _publish(store, episodes[0])
            audio.words = unreadable
            assert before[0] is True and _publish(store, episodes[0], force=True) == before
            assert len(audio.read) == 2
        assert _opening(store, episodes[0]).shows_name is True

    def test_an_opening_matched_with_the_previous_season_isnt_read(self, store, episodes):
        """Such a match never confirms a short opening, whatever its frames show."""
        folder = os.path.join(os.path.dirname(os.path.dirname(episodes[0])), "Season 33")
        os.mkdir(folder)
        first = os.path.join(folder, "Top Gear (2002) - S33E01.mkv")
        with open(first, "wb") as file:
            file.write(b"x" * 200)
        with Audio(points=_points(14.0), words=NAME) as audio:
            for path in episodes:
                _publish(store, path)
            audio.read.clear()
            _publish(store, first)
            (found,) = store.get_evidence(store.get_file(first).id)
            assert found.source is Source.SEASON_AUDIO_PREVIOUS and found.shows_name is None
            assert season.season_audio_needs_worker(store.get_file(first), season_context(store, first)) is False
        assert audio.read == []

    def test_reading_frames_is_a_workers_job(self, store, episodes):
        with Audio(points=_points(14.0), words=LOGO):
            _publish(store, episodes[0])  # fingerprints the season
            _publish(store, episodes[1])
            rec = store.get_file(episodes[1])
            assert season.season_audio_needs_worker(rec, season_context(store, episodes[1])) is False  # read already
            store.replace_evidence(rec.id, Source.SEASON_AUDIO, [_opening(store, episodes[1])], version=1)
            assert season.season_audio_needs_worker(rec, season_context(store, episodes[1])) is True

    @pytest.mark.parametrize(
        "error",
        [
            frames.DecodeCancelledError("cancelled"),
            textdet_helper.TextDetCancelledError("cancelled"),
            textdet_helper.TextDetShuttingDownError("shutting down"),
        ],
    )
    def test_a_read_stopped_part_way_stores_no_answer(self, store, episodes, error):
        def cancelled(_path):
            raise error

        with Audio(points=_points(14.0), words=cancelled):
            _run(season_context(store, episodes[0]), episodes[0], {"plex-1": ready_publisher()}, stage="process")
        assert store.get_detector_run(store.get_file(episodes[0]).id, Source.SEASON_AUDIO) is None

    @pytest.mark.parametrize(
        "error", [frames.DecodeTimeoutError("timed out"), textdet_helper.TextDetUnavailableError("no helper")]
    )
    def test_a_read_that_fails_as_the_job_is_cancelled_stores_no_answer(self, store, episodes, error):
        """A cancel can surface as an ordinary failure, which would otherwise hold the opening for a day."""

        def fails(_path):
            raise error

        stat = os.stat(episodes[0])
        rec = store.upsert_file(
            FileIdentity(episodes[0], stat.st_size, stat.st_mtime_ns),
            duration_ms=DUR,
            season_key=os.path.dirname(episodes[0]),
            is_movie=False,
        )
        with (
            Audio(points=_points(14.0), words=fails) as audio,
            pytest.raises(pipeline_context.DetectorUnavailableError),
        ):
            season.detect_season_audio(
                rec, ctx=season_context(store, episodes[0]), cancel_check=lambda: bool(audio.read)
            )
        assert len(audio.read) == 1
        assert store.get_detector_run(store.get_file(episodes[0]).id, Source.SEASON_AUDIO) is None

    @pytest.mark.parametrize(("gpu", "gpu_worker"), [("INTEL", True), (None, True), (None, False)])
    def test_the_worker_and_its_device_reach_the_read(self, store, episodes, gpu, gpu_worker):
        device = "/dev/dri/renderD128" if gpu else None
        with Audio(points=_points(14.0), words=NAME) as audio:
            _publish(store, episodes[0])
            audio.read.clear()
            season.detect_season_audio(
                store.get_file(episodes[0]), ctx=season_context(store, episodes[0], force=True), gpu=gpu,
                gpu_device_path=device, gpu_worker=gpu_worker, ffmpeg_threads=3,
            )  # fmt: skip
        ((_path, _end_s, how),) = audio.read
        assert (how["gpu"], how["gpu_device_path"], how["gpu_worker"]) == (gpu, device, gpu_worker)
        assert how["ffmpeg_threads"] == 3

    @pytest.mark.parametrize("on_node", [True, False])
    def test_titles_after_a_scene_are_read_from_their_start_on(self, monkeypatch, on_node):
        asked = []
        reader, other = (remote_ops, title_text) if on_node else (title_text, remote_ops)
        monkeypatch.setattr(other, "read_opening", MagicMock(side_effect=AssertionError))
        monkeypatch.setattr(
            reader, "read_opening",
            lambda path, end_s, **how: asked.append((end_s, how["start_s"], how["ffmpeg"]))
            or title_text.FramesRead([[], ["Top Gear"]]),
        )  # fmt: skip
        with placed_on(Placement("n1", "NAS")) if on_node else contextlib.nullcontext():
            shown = title_text.look_for_name(
                PATH, 30.0, ffmpeg="/ff", original_title=None, other_shows=tuple, start_s=20.0, gpu=None
            )
        assert asked == [(30.0, 20.0, "/ff")] and shown == ([20.5], [], [], [])

    @pytest.mark.parametrize("others", [("Fargo Nights", "Westworld"), ("Westworld",)], ids=["two-others", "one"])
    def test_a_promo_naming_other_shows_of_the_library_isnt_the_titles(self, store, episodes, tmp_path, others):
        rec = self._stored(store, episodes)
        for name in ("Fargo Nights", "Westworld"):
            other = tmp_path / "media" / "tv" / name / "Season 01" / f"{name} - S01E01.mkv"
            other.parent.mkdir(parents=True)
            other.write_bytes(b"x")
            store.upsert_file(
                FileIdentity(str(other), 1, 1), duration_ms=1, season_key=str(other.parent), is_movie=False
            )
        with Audio(points=_points(14.0), words=lambda _path: [["TOP GEAR"], *([name] for name in others)]):
            answer = season.detect_season_audio(rec, ctx=season_context(store, episodes[0], force=True))
        assert answer.candidates[0].shows_name is (len(others) < 2)

    def test_a_remote_worker_reads_on_its_node(self, store, episodes, monkeypatch):
        asked = []
        monkeypatch.setattr(
            remote_ops,
            "read_opening",
            lambda path, end_s, **how: asked.append((path, how["gpu_worker"]))
            or title_text.FramesRead([["Top Gear"]]),
        )  # fmt: skip
        monkeypatch.setattr(remote_ops, "compute_fingerprint", lambda path, *_a, **_k: _points(14.0)(path))
        rec = self._stored(store, episodes)
        ctx = season_context(store, episodes[0], force=True)
        with Audio(points=_points(14.0)) as audio, placed_on(Placement("n1", "NAS")):
            answer = season.detect_season_audio(rec, ctx=ctx)
        assert answer.candidates[0].shows_name is True
        assert asked == [(episodes[0], False)] and audio.read == []

    @staticmethod
    def _stored(store, episodes):
        with Audio(points=_points(14.0)):
            _publish(store, episodes[0])
        return store.get_file(episodes[0])


LISTED_S = (200.0, 212.0)
WITHOUT_INTRODB = {**SEASON_RAW, "sources": [{"id": "introdb", "enabled": False}, *SEASON_RAW["sources"]]}


def _card_at(*seconds: float, words: tuple[str, ...] = ("TOP GEAR",)):
    """The words of a read that starts a second before ``LISTED_S``, the show's name on these seconds of the file."""
    return lambda _path: [
        list(words) if LISTED_S[0] - 1 + frame / title_text.FPS in seconds else [] for frame in range(60)
    ]


class TestAnOpeningListedAsLonger:
    """Black Mirror: the episode's own title card follows the opening, and only the listing has it."""

    CARDS = {
        "show": ["TOP GEAR"],
        "episode": ["The Waldo Moment"],
        "most-of-it": ["WALDO MOMENT"],
        "credit": ["BY SOMEONE"],
    }

    @pytest.fixture
    def named(self, episodes):
        path = episodes[0].replace("S32E01.mkv", "S32E01 - The Waldo Moment [Bluray-1080p].mkv")
        os.rename(episodes[0], path)
        return [path, *episodes[1:]]

    def _run(self, store, paths, listed_s: float, card: str, at=(16.5, 18.0), listed_from_s=0.0, **kwargs):
        words = lambda _path: [self.CARDS[card] if frame / 2 in at else [] for frame in range(60)]  # noqa: E731
        with Audio(points=_points(14.0), words=words) as audio:
            _publish(store, paths[1])
            _publish(store, paths[0])
            rec = store.get_file(paths[0])
            audio.read.clear()
            times = round(listed_from_s * 1000), round(listed_s * 1000)
            listing = Candidate(MarkerType.INTRO, *times, Source.INTRODB)
            store.replace_evidence(rec.id, Source.INTRODB, [listing])
            ctx = season_context(store, paths[0], **kwargs)
            assert season.season_audio_needs_worker(rec, ctx)
            answer = season.detect_season_audio(rec, ctx=ctx)
        ((_path, read_to_s, _how),) = audio.read[-1:]
        return rec, answer, read_to_s

    @pytest.mark.parametrize(
        ("card", "end_s", "named_so"),
        [("show", 18.5, True), ("episode", 18.5, True), ("most-of-it", 18.5, True), ("credit", 14.0, False)],
    )
    def test_it_ends_with_the_last_card_of_the_show_or_the_episode(self, store, named, card, end_s, named_so):
        _rec, answer, read_to_s = self._run(store, named, 20.0, card)
        (found,) = answer.candidates
        assert found.end_ms / 1000 == pytest.approx(end_s, abs=0.3) and found.shows_name is named_so
        assert read_to_s == 20.0

    @pytest.mark.parametrize(("listed_from_s", "end_s"), [(9.0, 18.5), (15.0, 14.0)])
    def test_the_listing_can_start_inside_the_opening_but_not_after_it(self, store, named, listed_from_s, end_s):
        """A Real Bug's Life: a channel's logo comes first, and the listing starts at the title card."""
        _rec, answer, _read_to_s = self._run(store, named, 20.0, "show", listed_from_s=listed_from_s)
        (found,) = answer.candidates
        assert (found.start_ms, found.end_ms / 1000) == (0, pytest.approx(end_s, abs=0.3))

    def test_the_intro_runs_to_that_card_although_the_season_plays_less_of_it(self, store, named):
        """SkipDB stops short, and the season's other episodes play only the sound before the card."""
        rec, answer, _read_to_s = self._run(store, named, 20.0, "episode")
        store.replace_evidence(rec.id, Source.SKIPDB, [Candidate(MarkerType.INTRO, 0, 10_000, Source.SKIPDB)])
        store.replace_evidence(
            rec.id, Source.SEASON_AUDIO, answer.candidates, version=season_files.SEASON_AUDIO_ANSWER_VERSION
        )
        set_detector_run(store, rec.id, Source.SEASON_AUDIO, answer.signature)
        with Audio(points=_points(14.0)):
            decision = intro_passes.decide_from_stored(
                season_context(store, named[0]), rec, frozenset({MarkerType.INTRO})
            )[MarkerType.INTRO]
        assert [(m.start_ms, m.end_ms) for m in decision.markers] == [(0, 18_500)]

    def test_titles_showing_the_name_outlast_a_listing_and_what_the_season_plays(self, store, episodes):
        """Futurama S07E03: listed to 17.6 s, and most episodes share less of it than the few that tell its titles."""
        with Audio(points=_points(14.0)):
            for path in episodes:
                _publish(store, path)
            rec = store.get_file(episodes[0])
            _list(store, episodes[0], (0.0, 17.6))
            titles = Candidate(
                MarkerType.INTRO, 400, 25_600, Source.SEASON_AUDIO, confidence=0.25, origin="1/4", shows_name=True
            )
            version = season_files.SEASON_AUDIO_ANSWER_VERSION
            store.replace_evidence(rec.id, Source.SEASON_AUDIO, [titles], version=version)
            decision = intro_passes.decide_from_stored(
                season_context(store, episodes[0]), rec, frozenset({MarkerType.INTRO})
            )
        assert [(m.start_ms, m.end_ms) for m in decision[MarkerType.INTRO].markers] == [(400, 25_600)]

    def test_it_doesnt_move_the_end_two_listings_agree_on(self, store, named):
        """However many episodes play a short opening, its name on screen only gives an intro where nothing else
        does."""
        with Audio(points=_points(18.0)):
            _publish(store, named[0])
            opening = Candidate(MarkerType.INTRO, 0, 18_000, Source.SEASON_AUDIO, 1.0, "3/3", shows_name=True)
            rec = store.get_file(named[0])
            store.replace_evidence(
                rec.id, Source.SEASON_AUDIO, [opening], version=season_files.SEASON_AUDIO_ANSWER_VERSION
            )
            for source in (Source.INTRODB, Source.SKIPDB):
                _list(store, named[0], (0.0, 14.0), source=source)
            decision = intro_passes.decide_from_stored(
                season_context(store, named[0]), rec, frozenset({MarkerType.INTRO})
            )[MarkerType.INTRO]
        assert [(m.start_ms, m.end_ms) for m in decision.markers] == [(0, 14_000)]

    def test_a_card_after_what_is_listed_doesnt_count(self):
        """The read can be an earlier one, of more of the file."""
        opening = IntroSegment(0.0, 14.0, 3)
        for shown in (title_text.NameShown([16.0, 80.0], []), title_text.NameShown([], [], [16.0, 80.0])):
            assert season_listed._with_cards_after(opening, 20.0, shown).end_s == 16.5

    def test_a_listing_well_past_it_isnt_the_same_opening(self, store, named):
        """It holds a scene."""
        _rec, answer, _read_to_s = self._run(store, named, 26.0, "episode")
        (found,) = answer.candidates
        assert found.end_ms / 1000 == pytest.approx(14.0, abs=0.3) and found.shows_name is False

    def test_the_frames_are_read_once_but_for_a_re_detect(self, store, named):
        rec, answer, _read_to_s = self._run(store, named, 20.0, "episode")
        store.replace_evidence(
            rec.id, Source.SEASON_AUDIO, answer.candidates, version=season_files.SEASON_AUDIO_ANSWER_VERSION
        )
        set_detector_run(store, rec.id, Source.SEASON_AUDIO, answer.signature)
        with Audio(points=_points(14.0)) as audio:
            ctx = season_context(store, named[0])
            assert not season.season_audio_due(rec, ctx) and not season.season_audio_needs_worker(rec, ctx)
            assert season.detect_season_audio(rec, ctx=ctx) == answer and audio.read == []
            forced = season_context(store, named[0], force=True)
            assert season.season_audio_needs_worker(rec, forced)
            season.detect_season_audio(rec, ctx=forced)
            assert len(audio.read) == 1


def _list(store, path, *spans_s: tuple[float, float], source=Source.INTRODB) -> None:
    found = [Candidate(MarkerType.INTRO, round(a * 1000), round(b * 1000), source) for a, b in spans_s]
    store.replace_evidence(store.get_file(path).id, source, found)


def _look(store, path, raw=SEASON_RAW, **kwargs):
    """The season audio step, its answer stored as the pipeline does, and the intro decided from it."""
    ctx, rec = season_context(store, path, raw, **kwargs), store.get_file(path)
    answer = season.detect_season_audio(rec, ctx=ctx)
    version = season_files.SEASON_AUDIO_ANSWER_VERSION
    store.replace_evidence(rec.id, Source.SEASON_AUDIO, answer.candidates, version=version)
    set_detector_run(store, rec.id, Source.SEASON_AUDIO, answer.signature)
    types = frozenset({MarkerType.INTRO})
    decision = intro_passes.decide_from_stored(season_context(store, path, raw), rec, types)[MarkerType.INTRO]
    store.save_decisions(rec.id, {MarkerType.INTRO: decision}, settings_fingerprint="f")
    return [(m.start_ms / 1000, m.end_ms / 1000, m.decided_by) for m in decision.markers]


class TestTitlesListedOnline:
    """Title cards no other episode tells: a name over a scene (Grey's Anatomy)."""

    @staticmethod
    def _unshared(path: str) -> np.ndarray:
        return noise(zlib.crc32(os.path.basename(path).encode()), N_POINTS)

    @pytest.mark.parametrize(
        ("words", "card"),
        [
            (_card_at(205.0, 206.0), (203.0, 209.0)),
            (_card_at(205.0, words=("TOP GEAR", "Starring Someone")), (203.0, 208.0)),
            (_card_at(205.0, words=("PREVIOUSLY ON", "TOP GEAR")), None),
            (_card_at(200.5, 211.0), (200.0, 212.0)),
            (_card_at(212.0, 213.5), (210.0, 213.5)),
            (_card_at(205.0, words=("BBC",)), None),
        ],
        ids=["name", "beside-other-words", "previously-on", "as-long-as-listed", "just-after-the-end", "another-name"],
    )
    def test_the_card_with_the_shows_name_counts(self, store, episodes, words, card):
        with Audio(points=self._unshared, words=words) as audio:
            _publish(store, episodes[0])
            _list(store, episodes[0], LISTED_S)
            found = _look(store, episodes[0])
        assert found == ([] if card is None else [(*card, ("introdb", "season_audio"))])
        ((path, read_to_s, how),) = audio.read
        assert (path, read_to_s, how["start_s"]) == (episodes[0], 212.0 + season_listed.NAME_READ_FURTHER_S, 199.0)

    def test_the_name_elsewhere_in_the_file_doesnt_stretch_them(self):
        """The read can be an earlier one, of more of the file."""
        listed = IntroSegment(200.0, 212.0, 0)
        assert season_listed.titles_listed(listed, title_text.NameShown([5.0, 205.0, 300.0], []))[:2] == (203.0, 208.0)
        assert season_listed.titles_listed(listed, title_text.NameShown([5.0], [300.0])) is None

    def test_a_logo_at_the_start_isnt_their_first_part(self, store, episodes):
        """Iwájú: Disney's logo until 12 s, read first, and then a card with the name."""
        card = [["TOP GEAR"] if 6 <= frame <= 8 else [] for frame in range(60)]  # 13 to 14 s, when read from 10 s
        with Audio(points=_points(12.0)) as audio:
            audio.words = lambda _path: card if audio.read[-1][2]["start_s"] else []
            _publish(store, episodes[0])
            _list(store, episodes[0], (11.0, 26.0))
            assert _look(store, episodes[0]) == [(11.0, 17.0, ("introdb", "season_audio"))]

    def test_a_listing_that_comes_later_is_read_then_and_once(self, store, episodes):
        with Audio(points=self._unshared, words=_card_at()) as audio:
            _publish(store, episodes[0])
            assert _look(store, episodes[0]) == [] and audio.read == []
            rec, due = (
                store.get_file(episodes[0]),
                lambda: season.season_audio_due(rec, season_context(store, episodes[0])),
            )
            assert not due()
            _list(store, episodes[0], LISTED_S)
            assert due() and season.season_audio_needs_worker(rec, season_context(store, episodes[0]))
            assert _look(store, episodes[0]) == [] and len(audio.read) == 1
            assert not due() and not season.season_audio_needs_worker(rec, season_context(store, episodes[0]))
            assert _look(store, episodes[0]) == [] and len(audio.read) == 1

    @pytest.mark.parametrize("why", ["heard-in-others", "known-in-others", "turned-off", "too-long"])
    def test_it_isnt_read_when(self, store, episodes, why):
        raw = WITHOUT_INTRODB if why == "turned-off" else SEASON_RAW
        starts = dict(zip(episodes, (200.0, 40.0, 90.0, None), strict=True))

        def points(path: str) -> np.ndarray:
            body, at = self._unshared(path), starts[path] if why.endswith("in-others") else None
            if at is not None:
                Plant(77, at, 8.0).into(body, 0)  # too short for the season to tell
            return body

        with Audio(points=points, words=_card_at(205.0)) as audio:
            for path in episodes:
                _publish(store, path)
            _list(store, episodes[0], (200.0, 501.0) if why == "too-long" else (200.0, 208.0))
            if why == "known-in-others":
                _list(store, episodes[0], (400.0, 430.0))
                for path in episodes[1:3]:
                    start_ms = round(starts[path] * 1000)
                    known = Marker(MarkerType.INTRO, start_ms, start_ms + 8_000, ())
                    lock_marker(store, store.get_file(path).id, (known,))
            audio.read.clear()
            _look(store, episodes[0], raw)
        assert audio.read == []


class TestTitlesListedElsewhere:
    """Season audio hears the titles after a scene, and the only listing is of another part of the file."""

    RECAP_S = (0.0, 90.0)
    AT = (120.0, 200.0, 150.0, 90.0)  # where each episode plays them
    LENGTH_S = 14.0

    def _heard(self, paths, words, at=AT):
        """Every episode's sound; ``words`` are the texts on screen at these seconds of the file."""
        starts = dict(zip(paths, at, strict=True))

        def points(path: str) -> np.ndarray:
            body = noise(zlib.crc32(os.path.basename(path).encode()), N_POINTS)
            if starts[path] is not None:
                Plant(77, starts[path], self.LENGTH_S).into(body, 0)
            return body

        audio = Audio(points=points)
        audio.words = lambda _path: [
            words.get(round(audio.read[-1][2]["start_s"] * title_text.FPS + frame) / title_text.FPS, [])
            for frame in range(400)
        ]
        return audio

    @staticmethod
    def _undecided(store, paths) -> None:
        """Every episode's sound known, and no intro that could tell another's (``known_titles``)."""
        nothing = TypeDecision(MarkerType.INTRO, DecisionStatus.NO_EVIDENCE, (), None, "no evidence")
        for path in paths:
            _publish(store, path)
        for path in paths:
            store.save_decisions(store.get_file(path).id, {MarkerType.INTRO: nothing}, settings_fingerprint="f")

    def _found(self, store, paths, words, listed=RECAP_S, at=AT, **kwargs):
        with self._heard(paths, words, at) as audio:
            self._undecided(store, paths)
            audio.read.clear()
            _list(store, paths[0], listed)
            assert season.season_audio_needs_worker(store.get_file(paths[0]), season_context(store, paths[0]))
            found = _look(store, paths[0], **kwargs)
        return [(round(start), round(end)) for start, end, _by in found], audio.read

    TITLES, LISTED, NONE = [(120, 134)], [(40, 45)], []
    FEW = (120.0, 200.0, 150.0, None)  # too few others play them to count without the name

    @pytest.mark.parametrize(
        ("words", "at", "found"),
        [
            ({125.0: ["TOP GEAR"]}, FEW, TITLES),
            ({125.0: ["TOP GEAR", "with", "Someone"]}, FEW, TITLES),
            ({135.5: ["TOP GEAR"]}, FEW, TITLES),
            ({140.0: ["TOP GEAR"]}, FEW, NONE),
            ({}, AT, TITLES),
            ({42.0: ["TOP GEAR"]}, AT, LISTED),
            ({2.0: ["PREVIOUSLY ON", "TOP GEAR"], 42.0: ["TOP GEAR"]}, AT, TITLES),
            ({125.0: ["TOP GEAR"], 42.0: ["TOP GEAR"]}, AT, TITLES),
            ({}, FEW, NONE),
            ({}, (15.0, 200.0, 150.0, 90.0), NONE),
        ],
        ids=[
            "name-in-them",
            "name-beside-the-cast",
            "name-just-after",
            "name-later",
            "name-in-neither",
            "name-in-the-listing",
            "name-at-the-end-of-a-recap",
            "name-in-both",
            "two-others-and-no-name",
            "near-the-start-and-no-name",
        ],
    )
    def test_the_name_or_enough_of_the_season_tells_which_is_right(self, store, episodes, words, at, found):
        listed = (100.0, 119.0) if at[0] < 30 else self.RECAP_S
        assert self._found(store, episodes, words, listed, at)[0] == found

    def test_only_their_frames_are_read_when_they_show_the_name(self, store, episodes):
        _found, ((path, read_to_s, how),) = self._found(store, episodes, {125.0: ["TOP GEAR"]})
        assert (path, round(read_to_s), round(how["start_s"])) == (episodes[0], 134, 119)

    def test_a_listing_that_holds_some_of_them_can_be_longer_titles(self, store, episodes):
        assert self._found(store, episodes, {}, (90.0, 122.0))[0] == self.NONE

    def test_an_opening_listed_that_others_play_too_doesnt_come_before_them(self, store, episodes):
        """A logo at the start, listed as the intro; without the titles it would count (``heard_opening``)."""
        logo, titles = (
            Plant(99, 0.0, 12.0),
            {path: Plant(77, at, 14.0) for path, at in zip(episodes, self.AT, strict=True)},
        )

        def points(path: str) -> np.ndarray:
            body = noise(zlib.crc32(os.path.basename(path).encode()), N_POINTS)
            logo.into(body, 0)
            titles[path].into(body, 0)
            return body

        with Audio(points=points) as audio:
            audio.words = lambda _path: [
                ["TOP GEAR"] if audio.read[-1][2]["start_s"] + frame / title_text.FPS > 124 else []
                for frame in range(60)
            ]
            self._undecided(store, episodes)
            _list(store, episodes[0], (0.0, 12.0))
            found = _look(store, episodes[0])
        assert [(round(start), round(end)) for start, end, _by in found] == self.TITLES

    @pytest.mark.parametrize(
        ("listings", "source"),
        [
            ([(0.0, 90.0), (121.0, 133.0)], Source.INTRODB),
            ([(0.0, 90.0), (121.0, 133.0)], Source.CHAPTERS),
            ([(100.0, 127.0)], Source.INTRODB),
        ],
        ids=["listed-there-too", "chapter-there", "listing-holds-some-of-them"],
    )
    def test_they_arent_read_when(self, store, episodes, listings, source):
        *elsewhere, there = listings
        with self._heard(episodes, {}) as audio:
            self._undecided(store, episodes)
            audio.read.clear()
            for span in elsewhere:
                _list(store, episodes[0], span, source=Source.SKIPDB)
            _list(store, episodes[0], there, source=source)
            _look(store, episodes[0])
        assert audio.read == []

    def test_titles_whose_frames_cant_be_read_dont_outweigh_a_listing(self, store, episodes):
        with self._heard(episodes, {}) as audio:
            self._undecided(store, episodes)
            _list(store, episodes[0], self.RECAP_S)
            audio.words = MagicMock(side_effect=frames.DecodeTimeoutError("timed out"))
            assert _look(store, episodes[0]) == []
        assert audio.words.called

    @pytest.mark.parametrize("off", ["introdb", "season_audio"])
    def test_answers_of_a_source_turned_off_dont_count(self, store, episodes, off):
        """What people list over the titles there would keep them from counting; season audio's own can't count."""
        every, without = ([{"id": "theintrodb", "enabled": True}, {"id": off, "enabled": on}] for on in (True, False))
        with self._heard(episodes, {}):
            self._undecided(store, episodes)
            _list(store, episodes[0], self.RECAP_S, source=Source.THEINTRODB)
            _look(store, episodes[0], {**SEASON_RAW, "sources": every})
            _list(store, episodes[0], (100.0, 125.0))
            raw = {**SEASON_RAW, "sources": without}
            rec, types = store.get_file(episodes[0]), frozenset({MarkerType.INTRO})
            found = intro_passes.decide_from_stored(season_context(store, episodes[0], raw), rec, types)[
                MarkerType.INTRO
            ].markers
        assert [round(m.start_ms / 1000) for m in found] == ([120] if off == "introdb" else [])

    def test_a_chapter_agreeing_listings_contradict_doesnt_come_back(self, store, episodes):
        raw = {**SEASON_RAW, "sources": [{"id": "theintrodb", "enabled": True}, {"id": "skipdb", "enabled": True}]}
        with self._heard(episodes, {125.0: ["TOP GEAR"]}):
            self._undecided(store, episodes)
            for source in (Source.THEINTRODB, Source.SKIPDB):
                _list(store, episodes[0], (300.0, 330.0), source=source)
            _list(store, episodes[0], (400.0, 430.0), source=Source.CHAPTERS)
            assert _look(store, episodes[0], raw) == []

    def test_a_short_opening_isnt_these_titles(self, store, episodes):
        """A channel's promo names the show too."""
        with self._heard(episodes, {5.0: ["TOP GEAR"]}, (0.0, 0.0, 0.0, 0.0)):
            self._undecided(store, episodes)
            _list(store, episodes[0], (100.0, 130.0), source=Source.SKIPDB)
            assert _look(store, episodes[0]) == []
        (opening,) = [c for c in store.get_evidence(store.get_file(episodes[0]).id) if c.source is Source.SEASON_AUDIO]
        assert (opening.start_ms, opening.shows_name) == (0, True)

    def test_another_listing_that_holds_some_of_them_doesnt_keep_them_from_being_read(self, store, episodes):
        """Resident Alien: one lists a scene, another the titles and some of the scene after them."""
        with self._heard(episodes, {125.0: ["TOP GEAR"]}):
            self._undecided(store, episodes)
            _list(store, episodes[0], (300.0, 325.0))
            _list(store, episodes[0], (124.0, 145.0), source=Source.SKIPDB)
            assert [(round(start), round(end)) for start, end, _by in _look(store, episodes[0])] == self.TITLES

    def test_a_servers_own_marker_elsewhere_still_counts(self, store, episodes):
        raw = {**SEASON_RAW, "sources": [*SEASON_RAW["sources"], {"id": "server_markers", "enabled": True}]}
        with self._heard(episodes, {125.0: ["TOP GEAR"]}):
            self._undecided(store, episodes)
            _list(store, episodes[0], self.RECAP_S)
            _list(store, episodes[0], (300.0, 330.0), source=Source.SERVER_MARKERS)
            assert _look(store, episodes[0], raw) == []

    @pytest.mark.parametrize("stale", [True, False], ids=["of-an-earlier-file", "of-this-file"])
    def test_a_servers_marker_on_them_saves_reading_them_only_when_it_counts(self, store, episodes, stale):
        """Law & Order SVU S25E07: Plex's marker was made for the file this one replaced, so it confirms nothing."""
        raw = {**SEASON_RAW, "sources": [*SEASON_RAW["sources"], {"id": "server_markers", "enabled": True}]}
        marker = Candidate(MarkerType.INTRO, 120_000, 134_000, Source.SERVER_MARKERS, stale=stale)
        with self._heard(episodes, {125.0: ["TOP GEAR"]}) as audio:
            self._undecided(store, episodes)
            _list(store, episodes[0], self.RECAP_S)
            store.replace_evidence(store.get_file(episodes[0]).id, Source.SERVER_MARKERS, [marker])
            assert [(round(start), round(end)) for start, end, _by in _look(store, episodes[0], raw)] == self.TITLES
        assert len(audio.read) == stale

    def test_a_listing_that_comes_later_is_read_against_once(self, store, episodes):
        with self._heard(episodes, {125.0: ["TOP GEAR"]}) as audio:
            self._undecided(store, episodes)
            assert len(_look(store, episodes[0])) == 1 and audio.read == []
            rec, due = (
                store.get_file(episodes[0]),
                lambda: season.season_audio_due(rec, season_context(store, episodes[0])),
            )
            assert not due()
            _list(store, episodes[0], self.RECAP_S)
            assert due()
            assert len(_look(store, episodes[0])) == 1 and len(audio.read) == 1
            assert not due() and not season.season_audio_needs_worker(rec, season_context(store, episodes[0]))
            assert len(_look(store, episodes[0])) == 1 and len(audio.read) == 1
