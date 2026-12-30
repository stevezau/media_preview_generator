"""Chapter extraction at rounded video endpoints and with container HDR metadata."""

import errno
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from PIL import Image

from media_preview_generator.processing import chapters


@pytest.fixture
def extraction(tmp_path, monkeypatch):
    output = tmp_path / "chapter.jpg"
    track = SimpleNamespace(
        hdr_format=None,
        transfer_characteristics=None,
        color_primaries=None,
        matrix_coefficients=None,
        duration="10000",
    )
    config = SimpleNamespace(tonemap_algorithm="hable", ffmpeg_threads=2, thumbnail_quality=2)
    factory = MagicMock()
    monkeypatch.setattr(chapters, "create_ffmpeg_runner", factory)

    def successful_run(**kwargs):
        Image.new("RGB", (1280, 720)).save(output, "JPEG")
        return 0, 0, "", []

    factory.return_value = successful_run

    def extract(start=10000, *, container_duration=None, **kwargs):
        media = SimpleNamespace(video_tracks=[track])
        if container_duration is not None:
            media.general_tracks = [SimpleNamespace(duration=container_duration)]
        chapters.extract_chapter_frame("movie.mkv", start, output, config, media_info=media, **kwargs)

    return track, factory, extract, successful_run, output


@pytest.mark.parametrize("transfer,expected", [("PQ", "smpte2084"), ("HLG", "arib-std-b67")])
def test_declared_hdr_input_colors_reach_zscale(extraction, transfer, expected):
    track, factory, extract, _, _ = extraction
    track.transfer_characteristics = transfer
    track.color_primaries = "BT.2020"
    track.matrix_coefficients = "BT.2020 non-constant"
    extract(0)
    options = factory.call_args.kwargs
    assert options["path_kind"] == "hdr10_zscale"
    assert options["hdr10_zscale_chain"].startswith(f"zscale=tin={expected}:pin=bt2020:min=bt2020nc:t=linear")
    # Before the tone map the frame is only ever shrunk; a smaller video is enlarged after it.
    assert options["base_scale"] == "scale=w='min(iw,1280)':h=-2"
    assert options["hdr10_zscale_chain"].endswith(
        "format=yuv420p,scale=w=1280:h=-2:in_range=tv:out_range=pc,format=yuvj420p"
    )


@pytest.mark.parametrize("transfer,hdr", [(None, None), (None, "SMPTE ST 2086"), ("BT.709", None)])
def test_unknown_color_properties_are_not_invented(extraction, transfer, hdr):
    track, factory, extract, _, _ = extraction
    track.transfer_characteristics, track.hdr_format = transfer, hdr
    extract(0)
    chain = factory.call_args.kwargs["hdr10_zscale_chain"]
    assert "tin=" not in chain and "pin=" not in chain and "min=" not in chain
    assert factory.call_args.kwargs["path_kind"] == ("hdr10_zscale" if hdr else "sdr")


def test_incompatible_dolby_vision_is_still_rejected(extraction):
    track, factory, extract, _, _ = extraction
    track.hdr_format = "Dolby Vision"
    with pytest.raises(chapters.UnsupportedChapterFormatError):
        extract(0)
    factory.assert_not_called()


@pytest.mark.parametrize("empty_result", [(234, 0, "", ["No filtered frames for output stream"]), (0, 0, "", [])])
def test_final_frame_retry_is_bounded_and_keeps_runner_controls(extraction, empty_result):
    _, factory, extract, success, _ = extraction
    factory.side_effect = [lambda **kwargs: empty_result, success]
    cancel = MagicMock(return_value=False)
    pause = MagicMock(return_value=False)
    extract(10002, cancel_check=cancel, pause_check=pause, ffmpeg_threads_override=3)
    assert [call.kwargs["frame_args"].start_ms for call in factory.call_args_list] == [10002, 9002]
    for call in factory.call_args_list:
        assert call.kwargs["cancel_check"] is cancel
        assert call.kwargs["pause_check"] is pause
        assert call.kwargs["ffmpeg_threads_override"] == 3
        assert call.kwargs["gpu"] is None


def test_endpoint_retry_reaches_video_ending_before_container_duration(extraction):
    track, factory, extract, success, output = extraction
    track.duration = "5458458"
    last_frame_ms = 5457410

    def runner_for_seek(**options):
        if options["frame_args"].start_ms > last_frame_ms:
            return lambda **kwargs: (234, 0, "", ["No filtered frames for output stream"])
        return success

    factory.side_effect = runner_for_seek
    extract(5458240)
    assert [call.kwargs["frame_args"].start_ms for call in factory.call_args_list] == [5458240, 5457240]
    assert factory.call_args.kwargs["base_scale"] == "scale=w=1280:h=-2"
    assert factory.call_args.kwargs["frame_args"].output == str(output)


@pytest.mark.parametrize(
    "duration,start,expected",
    [(10000, 9750, 8750), (10000, 10250, 9250), (10000, 11000, 10000), (1200, 500, 0)],
)
def test_endpoint_retry_stays_within_one_second_before_chapter(extraction, duration, start, expected):
    track, factory, extract, success, _ = extraction
    track.duration = duration
    factory.side_effect = [lambda **kwargs: (234, 0, "", ["No filtered frames"]), success]
    extract(start)
    seeks = [call.kwargs["frame_args"].start_ms for call in factory.call_args_list]
    assert seeks == [start, expected]
    assert 0 < start - seeks[-1] <= 1000


def test_endpoint_retry_does_not_repeat_zero_timestamp(extraction):
    track, factory, extract, _, _ = extraction
    track.duration = 1000
    factory.return_value = lambda **kwargs: (234, 0, "", ["No filtered frames"])
    # Not "after the last video frame": the video has no frame at all.
    with pytest.raises(RuntimeError, match="FFmpeg exit 234"):
        extract(0)
    assert [call.kwargs["frame_args"].start_ms for call in factory.call_args_list] == [0]


@pytest.mark.parametrize("duration", [None, "unknown", float("nan"), float("inf"), 0, -10, 999])
def test_no_endpoint_retry_without_safe_video_duration(extraction, duration):
    track, factory, extract, _, _ = extraction
    track.duration = duration
    factory.return_value = lambda **kwargs: (234, 0, "", ["No filtered frames"])
    expected_error = ValueError if duration == 999 else RuntimeError
    expected_message = "outside the current video's duration" if duration == 999 else "FFmpeg exit 234"
    with pytest.raises(expected_error, match=expected_message):
        extract()
    assert [call.kwargs["frame_args"].start_ms for call in factory.call_args_list] == [10000]


@pytest.mark.parametrize(
    "start,stderr",
    [
        (1000, ["No filtered frames"]),
        (12000, ["No filtered frames"]),
        (10000, ["no path between colorspaces"]),
        (10000, ["File ended prematurely", "No filtered frames"]),
    ],
)
def test_no_retry_for_truncation_early_seek_or_other_filter_failure(extraction, start, stderr):
    _, factory, extract, _, _ = extraction
    factory.return_value = lambda **kwargs: (234, 0, "", stderr)
    expected_error = ValueError if start == 12000 else RuntimeError
    expected_message = "outside the current video's duration" if start == 12000 else "FFmpeg exit 234"
    with pytest.raises(expected_error, match=expected_message) as error:
        extract(start)
    assert [call.kwargs["frame_args"].start_ms for call in factory.call_args_list] == [start]
    if "File ended prematurely" in stderr:
        assert "source ended prematurely" in str(error.value)


def test_endpoint_fallback_only_runs_once(extraction):
    _, factory, extract, _, _ = extraction
    factory.return_value = lambda **kwargs: (234, 0, "", ["No filtered frames"])
    with pytest.raises(chapters.ChapterPastEndError):
        extract()
    assert factory.call_count == 2


def test_cancellation_prevents_endpoint_fallback(extraction):
    _, factory, extract, _, _ = extraction
    factory.return_value = lambda **kwargs: (234, 0, "", ["No filtered frames"])
    with pytest.raises(chapters.CancellationError):
        extract(cancel_check=MagicMock(side_effect=[False, True]))
    assert factory.call_count == 1


def test_invalid_image_does_not_trigger_endpoint_fallback(extraction):
    _, factory, extract, _, output = extraction

    def invalid_image(**kwargs):
        Image.new("RGB", (1278, 720)).save(output, "JPEG")
        return 0, 0, "", []

    factory.return_value = invalid_image
    with pytest.raises(ValueError, match="1280px"):
        extract()
    assert factory.call_count == 1


@pytest.mark.parametrize(
    "video_duration,container_duration,start,seeks",
    [
        # Where Eagles Dare: video ends at 9306.80s, MediaInfo reports 9308.43s, the last chapter starts at 9307.88s.
        ("9308433", "9308427", 9307881, [9307881, 9306881]),
        # Sweden vs Tunisia: no video duration, video ends at 6705.92s, container 6706.52s, chapter at 6706.10s.
        (None, "6706520", 6706100, [6706100]),
    ],
)
def test_final_chapter_after_last_video_frame_is_past_end(extraction, video_duration, container_duration, start, seeks):
    track, factory, extract, _, _ = extraction
    track.duration = video_duration
    factory.return_value = lambda **kwargs: (234, 0, "", ["No filtered frames"])
    with pytest.raises(chapters.ChapterPastEndError, match="after the last video frame"):
        extract(start, container_duration=container_duration)
    assert [call.kwargs["frame_args"].start_ms for call in factory.call_args_list] == seeks


@pytest.mark.parametrize(
    ("start", "past_end"),
    [
        (6705400, True),  # 1.1 s before the reported end
        (6704520, True),  # exactly the slack
        (6704519, False),
    ],
)
def test_no_frame_near_a_container_only_end_is_past_the_last_frame(extraction, start, past_end):
    track, factory, extract, _, _ = extraction
    track.duration = None
    factory.return_value = lambda **kwargs: (234, 0, "", ["No filtered frames"])
    expected, message = (
        (chapters.ChapterPastEndError, "after the last video frame") if past_end else (RuntimeError, "FFmpeg exit 234")
    )
    with pytest.raises(expected, match=message):
        extract(start, container_duration="6706520")
    # Only the container has a duration, so there is no second seek.
    assert [call.kwargs["frame_args"].start_ms for call in factory.call_args_list] == [start]


# What FFmpeg prints when a seek lands past the last frame and the JPEG encoder never gets one to open with.
_NOTHING_WRITTEN = [
    "[enc:mjpeg @ 0x1] Could not open encoder before EOF",
    "[out#0/image2 @ 0x2] Nothing was written into output file, because at least one of its streams received no packets.",
    "Conversion failed!",
]


def test_final_chapter_1_3s_before_mediainfo_end_falls_back_to_a_real_frame(extraction):
    # A Blu-ray rip: MediaInfo says the video lasts 2542.96s, its last frame is at 2541.497s, the last chapter
    # starts at 2541.62s, and FFmpeg reports "nothing was written" rather than "no filtered frames".
    track, factory, extract, success, _ = extraction
    track.duration = "2542960"
    last_frame_ms = 2541497

    def runner_for_seek(**options):
        if options["frame_args"].start_ms > last_frame_ms:
            return lambda **kwargs: (234, 0, "", _NOTHING_WRITTEN)
        return success

    factory.side_effect = runner_for_seek
    extract(2541620)
    assert [call.kwargs["frame_args"].start_ms for call in factory.call_args_list] == [2541620, 2540620]


def test_nothing_written_after_the_retry_either_is_past_the_last_frame(extraction):
    track, factory, extract, _, _ = extraction
    track.duration = "10000"
    factory.return_value = lambda **kwargs: (234, 0, "", _NOTHING_WRITTEN)
    with pytest.raises(chapters.ChapterPastEndError, match="after the last video frame"):
        extract(8500)
    assert [call.kwargs["frame_args"].start_ms for call in factory.call_args_list] == [8500, 7500]


def test_nothing_written_more_than_two_seconds_before_the_end_stays_a_failure(extraction):
    _, factory, extract, _, _ = extraction
    factory.return_value = lambda **kwargs: (234, 0, "", _NOTHING_WRITTEN)
    with pytest.raises(RuntimeError, match="FFmpeg exit 234"):
        extract(7999)
    assert [call.kwargs["frame_args"].start_ms for call in factory.call_args_list] == [7999]


def test_nothing_written_mid_file_is_still_a_failure(extraction):
    _, factory, extract, _, _ = extraction
    factory.return_value = lambda **kwargs: (234, 0, "", _NOTHING_WRITTEN)
    with pytest.raises(RuntimeError, match="FFmpeg exit 234"):
        extract(5000)
    assert factory.call_count == 1


def test_nothing_written_without_the_encoder_eof_line_is_not_taken_for_the_end(extraction):
    track, factory, extract, _, _ = extraction
    track.duration = "10000"
    factory.return_value = lambda **kwargs: (234, 0, "", [_NOTHING_WRITTEN[1], "Conversion failed!"])
    with pytest.raises(RuntimeError, match="FFmpeg exit 234"):
        extract(9500)
    assert factory.call_count == 1


@pytest.mark.parametrize(
    ("exit_code", "line", "reason"),
    [
        (228, "Task finished with error code: -28 (No space left on device)", "No space left on device"),
        (226, "Task finished with error code: -30 (Read-only file system)", "Read-only file system"),
    ],
    ids=["full", "read-only"],
)
def test_a_plex_folder_that_refuses_the_image_is_said_as_that(extraction, exit_code, line, reason):
    _, factory, extract, _, _ = extraction
    factory.return_value = lambda **kwargs: (exit_code, 0, "", [f"[out#0/image2 @ 0x1] {line}"])
    with pytest.raises(chapters.ChapterFolderError, match=f"Plex config folder: {reason}"):
        extract(0)
    assert factory.call_args.kwargs["output_folder_info"].name == "the Plex config folder"


@pytest.mark.parametrize(
    ("error", "path", "refused"),
    [
        (errno.ENOSPC, None, True),
        (errno.EROFS, "/plex/bundle/Contents/Chapters/.mpg-chapter-x", True),
        (errno.EACCES, "/plex/bundle/Contents/Chapters/chapter1.jpg", True),
        (errno.EACCES, "/plex/bundle", True),  # a folder on the way to the chapter folder
        (errno.EACCES, "/media/movie.mkv", False),  # reading the video
        (errno.EPERM, None, False),
        (errno.ENOENT, "/plex/bundle/Contents/Chapters/chapter1.jpg", False),
    ],
)
def test_only_a_write_the_chapter_folder_refused_counts_as_the_folders(error, path, refused):
    said = chapters._refused_bundle_write(OSError(error, "nope", path), Path("/plex/bundle/Contents/Chapters"))
    assert (said is not None) is refused
