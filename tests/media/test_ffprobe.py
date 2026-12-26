"""Tests for media_preview_generator.media.ffprobe."""

import json
import os
import signal
import subprocess
import threading
import time
from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.media import ffprobe as ffprobe_mod
from media_preview_generator.media.ffprobe import (
    IMPLAUSIBLE_LENGTH_MS,
    Chapter,
    ProbeError,
    ProbeStalledError,
    ProbeTimeoutError,
    VideoPacket,
    VideoPackets,
    ffprobe_path_for,
    kill_and_collect,
    last_video_time_s,
    probe_media,
    video_packets,
)
from media_preview_generator.subprocesses import bounded_process
from tests.helpers.waiting import wait_for

RUN = "media_preview_generator.media.ffprobe.subprocess.Popen"
# Display matrices as ffprobe prints them (``-show_entries stream_side_data=displaymatrix``) for ``-display_rotation
# 90``, for ``-display_hflip``, and for a stream shown as stored.
TURNED_90 = "\n00000000:           0      -65536           0\n00000001:       65536           0           0\n00000002:           0           0  1073741824\n"
MIRRORED = "\n00000000:      -65536           0           0\n00000001:           0       65536           0\n00000002:           0           0  1073741824\n"
AS_STORED = "\n00000000:       65536           0           0\n00000001:           0       65536           0\n00000002:           0           0  1073741824\n"


@pytest.fixture(autouse=True)
def _no_stuck_ffprobes():
    # The count is process-wide: one leaked from a test would stop the next test's ffprobe starting.
    assert ffprobe_mod.stuck_processes(ffprobe_mod.FFPROBE_REAPER) == 0
    yield
    assert ffprobe_mod.stuck_processes(ffprobe_mod.FFPROBE_REAPER) == 0


def _proc(returncode=0, stdout="", stderr=""):
    """A finished ffprobe as ``Popen`` hands it back."""
    proc = MagicMock()
    proc.returncode = returncode
    proc.communicate.return_value = (stdout, stderr)
    return proc


def _ok(payload):
    return _proc(stdout=json.dumps(payload))


def test_parses_duration_and_chapters_and_passes_exact_args():
    payload = {
        "format": {"duration": "1321.472000"},
        "chapters": [
            {"start_time": "0.000000", "end_time": "127.961000", "tags": {"title": "Chapter 1"}},
            {"start_time": "127.961000", "end_time": "159.826000", "tags": {"TITLE": "Title Sequence"}},
            {"start_time": "159.826000", "end_time": "1321.472000", "tags": {}},
        ],
    }
    proc = _ok(payload)
    with patch(RUN, return_value=proc) as run:
        probe = probe_media("/m/a.mkv", ffprobe="/usr/bin/ffprobe")
    args, kwargs = run.call_args
    assert args[0] == [
        "/usr/bin/ffprobe",
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_chapters",
        "-show_entries",
        "stream=codec_type,duration,avg_frame_rate,r_frame_rate:stream_disposition=attached_pic:stream_tags",
        "/m/a.mkv",
    ]
    assert kwargs == {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "encoding": "utf-8", "errors": "replace"}
    assert proc.communicate.call_args.kwargs == {"timeout": 60.0}
    assert probe.duration_ms == 1_321_472
    assert probe.chapters == (
        Chapter(0, 127_961, "Chapter 1"),
        Chapter(127_961, 159_826, "Title Sequence"),
        Chapter(159_826, 1_321_472, ""),
    )


@pytest.mark.parametrize(
    ("fmt", "expected"),
    [
        ({"start_time": "30000.000000"}, 30_000_000),  # a recorded-TV .ts with a PCR base
        ({"start_time": "0.000000"}, 0),
        ({"start_time": "-0.023000"}, -23),
        ({}, None),
        ({"start_time": "N/A"}, None),
    ],
)
def test_container_start_time(fmt, expected):
    # Credits timestamps are read with -copyts, so the container's own start has to be subtracted from them.
    with patch(RUN, return_value=_ok({"format": fmt, "chapters": []})):
        assert probe_media("/m/a.ts", ffprobe="ffprobe").start_time_ms == expected


def _video(avg, r="0/0", attached_pic=0, codec_type="video"):
    return {
        "codec_type": codec_type,
        "avg_frame_rate": avg,
        "r_frame_rate": r,
        "disposition": {"attached_pic": attached_pic},
    }


@pytest.mark.parametrize(
    ("streams", "expected"),
    [
        ([_video("25/1", "25/1")], 25.0),
        ([_video("24000/1001", "24000/1001")], 24000 / 1001),
        ([_video("0/0", "25/1")], 25.0),  # no average reported: the base rate
        ([_video("2997/125", "24000/1001")], 23.976),  # the average wins when there is one
        ([_video("90000/1", "90000/1", attached_pic=1), _video("25/1")], 25.0),  # cover art is no picture to play
        ([_video("0/0", codec_type="audio"), _video("24/1")], 24.0),
        ([_video("0/0", codec_type="audio")], None),  # no video stream
        ([_video("0/0", "0/0")], None),
        ([_video("N/A", "N/A")], None),
        ([_video("25/0", "x/y")], None),
        ([], None),
    ],
    ids=[
        "25",
        "23.976",
        "base-rate",
        "average-first",
        "cover-art",
        "audio-first",
        "audio-only",
        "zero",
        "n/a",
        "junk",
        "no-streams",
    ],  # fmt: skip
)
def test_the_first_video_streams_frame_rate(streams, expected):
    with patch(RUN, return_value=_ok({"format": {"duration": "60"}, "chapters": [], "streams": streams})):
        assert probe_media("/m/a.mkv", ffprobe="ffprobe").frame_rate == expected


def test_no_stream_list_is_no_frame_rate():
    with patch(RUN, return_value=_ok({"format": {"duration": "60"}, "chapters": []})):
        assert probe_media("/m/a.mkv", ffprobe="ffprobe").frame_rate is None


def _tagged(codec_type, duration, attached_pic=0):
    """A Matroska stream as ffprobe prints it: no ``duration`` of its own, its length in the muxer's DURATION tag."""
    return {"codec_type": codec_type, "tags": {"DURATION": duration}, "disposition": {"attached_pic": attached_pic}}


def test_a_subtitle_track_running_past_the_picture_doesnt_lengthen_the_file():
    # #434: a Blu-ray rip carrying the broadcast's subtitles, which run 7 min past the end of its video and audio.
    streams = [
        _tagged("video", "00:51:59.742000000"),
        _tagged("audio", "00:51:59.712000000"),
        {"codec_type": "subtitle", "duration": "3600.997000", "tags": {"DURATION": "00:59:39.621000000"}},
        {"codec_type": "video", "duration": "3600.997000", "disposition": {"attached_pic": 1}},  # cover art
    ]
    with patch(RUN, return_value=_ok({"format": {"duration": "3600.997000"}, "chapters": [], "streams": streams})):
        assert probe_media("/m/a.mkv", ffprobe="ffprobe").duration_ms == 3_119_742


def test_audio_running_on_past_the_video_is_the_files_length():
    # Video that stops while the audio plays on is a file cut short, and has to read as one.
    streams = [_tagged("video", "00:43:43.000000000"), _tagged("audio", "00:53:24.500000000")]
    with patch(RUN, return_value=_ok({"format": {"duration": "3204.5"}, "chapters": [], "streams": streams})):
        assert probe_media("/m/a.mkv", ffprobe="ffprobe").duration_ms == 3_204_500


def test_an_older_mkvmerges_language_named_duration_tag_is_read():
    # mkvmerge v45 writes DURATION-eng (The Porter: video and audio 55:54, a subtitle track to 1:44:14).
    streams = [
        {"codec_type": "video", "tags": {"BPS-eng": "8220707", "DURATION-eng": "00:55:54.960000000"}},
        {"codec_type": "audio", "tags": {"DURATION-eng": "00:55:54.944000000"}},
        {"codec_type": "subtitle", "duration": "6356.250000", "tags": {"DURATION-eng": "01:44:14.000000000"}},
    ]
    with patch(RUN, return_value=_ok({"format": {"duration": "6356.25"}, "chapters": [], "streams": streams})):
        assert probe_media("/m/a.mkv", ffprobe="ffprobe").duration_ms == 3_354_960


def test_a_streams_own_duration_is_read_as_an_mp4_gives_it():
    streams = [
        {"codec_type": "video", "duration": "1320.400000"},
        {"codec_type": "audio", "duration": "1321.000000"},
        {"codec_type": "subtitle", "duration": "1500.000000"},
    ]
    with patch(RUN, return_value=_ok({"format": {"duration": "1500.0"}, "chapters": [], "streams": streams})):
        assert probe_media("/m/a.mp4", ffprobe="ffprobe").duration_ms == 1_321_000


@pytest.mark.parametrize(
    "streams",
    [
        [],
        [{"codec_type": "video"}, {"codec_type": "audio", "duration": "N/A"}],
        [_tagged("video", "junk"), _tagged("audio", "0")],
        [{"codec_type": "subtitle", "duration": "60.0"}],
        # A commentary track muxed in later with tags, the picture without: its length isn't the file's.
        [{"codec_type": "video"}, _tagged("audio", "00:40:00.000000000")],
    ],
    ids=["no-streams", "none-stated", "unreadable", "subtitles-only", "video-unstated"],
)
def test_without_a_video_or_audio_length_the_containers_is_taken(streams):
    # A file whose header was written whole but whose data stops short (no per-stream lengths): as before.
    with patch(RUN, return_value=_ok({"format": {"duration": "1390.89"}, "chapters": [], "streams": streams})):
        assert probe_media("/m/a.mkv", ffprobe="ffprobe").duration_ms == 1_390_890


def test_a_stream_length_past_the_containers_is_capped_to_it():
    # A DURATION tag left from an earlier mux can't make the file look longer than it is (and read as cut short).
    streams = [_tagged("video", "02:00:00.000000000"), _tagged("audio", "00:23:10.000000000")]
    with patch(RUN, return_value=_ok({"format": {"duration": "1390.89"}, "chapters": [], "streams": streams})):
        assert probe_media("/m/a.mkv", ffprobe="ffprobe").duration_ms == 1_390_890


POLLUTED_CONTAINER_S = 4_297_767.936  # Mad Men S03E11: the container and its subtitle streams say 49 days


def _polluted_streams(video, audio, subtitle="1193:49:27.936000000"):
    sub = {"codec_type": "subtitle", "tags": {"DURATION": subtitle}} if subtitle else {"codec_type": "subtitle"}
    return [video, audio, sub]


@pytest.mark.parametrize(
    ("streams", "reads_end", "expected_ms"),
    [
        pytest.param(
            _polluted_streams({"codec_type": "video"}, {"codec_type": "audio"}), True, 2_820_500, id="polluted"
        ),
        pytest.param(
            _polluted_streams({"codec_type": "video"}, {"codec_type": "audio"}, subtitle=None),
            False,
            4_297_767_936,
            id="no-tags",
        ),
        pytest.param(
            _polluted_streams(_tagged("video", "00:47:00.500000000"), _tagged("audio", "00:47:00.480000000")),
            False,
            2_820_500,
            id="all-tags-unchanged",
        ),
        pytest.param(
            _polluted_streams({"codec_type": "video"}, {"codec_type": "audio"}, subtitle="1192:49:27.936000000"),
            False,
            4_297_767_936,
            id="subtitle-an-hour-short",
        ),
        pytest.param(
            _polluted_streams({"codec_type": "video"}, {"codec_type": "audio"}, subtitle="1193:49:27.436000000"),
            True,
            2_820_500,
            id="subtitle-half-a-second-short",
        ),
        pytest.param(
            _polluted_streams({"codec_type": "video"}, _tagged("audio", "1193:49:27.936000000"), subtitle=None),
            True,
            2_820_500,
            id="audio-states-the-length",
        ),
    ],
)
def test_untagged_picture_with_another_tracks_length_uses_video_end(streams, reads_end, expected_ms):
    payload = {"format": {"duration": str(POLLUTED_CONTAINER_S)}, "chapters": [], "streams": streams}
    with (
        patch(RUN, return_value=_ok(payload)),
        patch.object(ffprobe_mod, "last_video_time_s", return_value=2820.5) as end_read,
    ):
        found = probe_media("/m/a.mkv", ffprobe="/usr/bin/ffprobe", timeout_s=30.0)

    assert found.duration_ms == expected_ms
    assert end_read.called is reads_end
    if reads_end:
        end_read.assert_called_once_with(
            "/m/a.mkv",
            ffprobe="/usr/bin/ffprobe",
            from_s=pytest.approx(POLLUTED_CONTAINER_S - 10),
            timeout_s=30.0,
            max_span_s=60.0,
        )


def _sub(duration_s):
    return {"codec_type": "subtitle", "duration": str(duration_s)}


def _probe_with(container_s, streams, video_end_s):
    payload = {"format": {"duration": str(container_s)}, "chapters": [], "streams": streams}
    with (
        patch(RUN, return_value=_ok(payload)),
        patch.object(ffprobe_mod, "last_video_time_s", return_value=video_end_s) as end_read,
    ):
        return probe_media("/m/a.mkv", ffprobe="ffprobe"), end_read


def test_a_truncated_film_with_subtitle_lengths_keeps_its_real_runtime():
    # Iron Man 2: the container's 2 h 5 min is the film's runtime; the file stops at 51 min. Cut short, not healed.
    streams = [
        {"codec_type": "video"},
        {"codec_type": "audio"},
        _sub(7497.792),
        _sub(7497.792),
        {"codec_type": "video", "disposition": {"attached_pic": 1}, "duration": "7497.792"},
    ]
    found, end_read = _probe_with(7497.792, streams, 3070.859)
    assert found.duration_ms == 7_497_792
    end_read.assert_not_called()


@pytest.mark.parametrize(
    ("container_s", "expected_ms"),
    [(IMPLAUSIBLE_LENGTH_MS / 1000.0, IMPLAUSIBLE_LENGTH_MS), (IMPLAUSIBLE_LENGTH_MS / 1000.0 + 1, 1_000_000)],
    ids=["at-12h-kept", "over-12h-healed"],
)
def test_the_twelve_hour_boundary(container_s, expected_ms):
    streams = [{"codec_type": "video"}, {"codec_type": "audio"}, _sub(container_s)]
    found, end_read = _probe_with(container_s, streams, 1000.0)
    assert found.duration_ms == expected_ms
    assert end_read.called is (container_s > IMPLAUSIBLE_LENGTH_MS / 1000.0)


def test_an_over_12h_container_keeps_its_length_when_the_video_ends_past_half():
    streams = [{"codec_type": "video"}, {"codec_type": "audio"}, _sub(50_000.0)]
    assert _probe_with(50_000.0, streams, 30_000.0)[0].duration_ms == 50_000_000


@pytest.mark.parametrize("failure", [ProbeError("bad"), ProbeTimeoutError("slow"), ProbeStalledError("stuck"), None])
def test_probe_error_keeps_container_length(failure):
    # No answer from the end read (an error, or no packet) leaves the container's length: never a full read.
    streams = _polluted_streams({"codec_type": "video"}, {"codec_type": "audio"})
    payload = {"format": {"duration": "4297767.936"}, "chapters": [], "streams": streams}
    read = {"side_effect": failure} if failure else {"return_value": None}
    with patch(RUN, return_value=_ok(payload)), patch.object(ffprobe_mod, "last_video_time_s", **read):
        found = probe_media("/m/a.mkv", ffprobe="ffprobe")
    assert found.duration_ms == 4_297_767_936
    # Only a disk that never answered leaves the length unchecked, for the pipeline to ask again.
    assert found.end_read_unanswered is isinstance(failure, ProbeStalledError | ProbeTimeoutError)


def test_the_end_read_starts_after_the_containers_start_time():
    streams = _polluted_streams({"codec_type": "video"}, {"codec_type": "audio"})
    payload = {"format": {"duration": "50000", "start_time": "30000"}, "chapters": [], "streams": streams}
    streams[2]["tags"]["DURATION"] = "13:53:20.000000000"
    with (
        patch(RUN, return_value=_ok(payload)),
        patch.object(ffprobe_mod, "last_video_time_s", return_value=1000.0) as read,
    ):
        assert probe_media("/m/a.ts", ffprobe="ffprobe").duration_ms == 1_000_000
    assert read.call_args.kwargs["from_s"] == pytest.approx(79_990.0)


def test_missing_duration_is_none():
    with patch(RUN, return_value=_ok({"format": {}, "chapters": []})):
        assert probe_media("/m/a.mkv", ffprobe="ffprobe").duration_ms is None


@pytest.mark.parametrize(
    "side_effect",
    [
        FileNotFoundError("ffprobe"),
        PermissionError("ffprobe"),
        None,  # non-zero return code
    ],
)
def test_failures_raise_probe_error(side_effect):
    ret = _proc(returncode=1, stderr="Invalid data found when processing input")
    with patch(RUN, side_effect=side_effect, return_value=ret):
        with pytest.raises(ProbeError) as caught:
            probe_media("/m/a.mkv", ffprobe="ffprobe")
    assert type(caught.value) is ProbeError  # not a timeout: the credit text path doesn't back off for a day


def test_a_timeout_kills_ffprobe_and_is_a_probe_timeout():
    proc = _proc()
    proc.communicate.side_effect = [subprocess.TimeoutExpired(cmd="ffprobe", timeout=60), ("", "")]
    with patch(RUN, return_value=proc):
        with pytest.raises(
            ProbeTimeoutError, match=r"^ffprobe didn't answer within 60 s \(the disk or network share may be stalled\)$"
        ):
            probe_media("/m/a.mkv", ffprobe="ffprobe")
    proc.kill.assert_called_once_with()
    # Collected with a bounded wait, never subprocess.run's unbounded one.
    assert proc.communicate.call_args.kwargs == {"timeout": bounded_process.KILL_WAIT_S}


def test_a_byte_that_isnt_utf_8_in_ffprobes_message_is_still_a_probe_error(tmp_path):
    script = tmp_path / "ffprobe"
    script.write_text("#!/bin/sh\nprintf 'Am\\351lie.mkv: Invalid data' >&2\nexit 1\n")
    script.chmod(0o755)

    with pytest.raises(ProbeError, match="ffprobe exited 1 for /m/a.mkv: Am\ufffdlie.mkv: Invalid data"):
        probe_media("/m/a.mkv", ffprobe=str(script))


@pytest.mark.parametrize("holds_output", [False, True], ids=["exits-when-killed", "output-outlives-the-kill"])
def test_a_stalled_ffprobe_never_holds_its_caller(tmp_path, monkeypatch, holds_output):
    # A read stalled on a hard network mount leaves ffprobe unkillable and its pipes open for as long as the stall
    # lasts; here a process in a session of its own keeps them open after ffprobe is killed, the same shape.
    monkeypatch.setattr(bounded_process, "KILL_WAIT_S", 0.2)
    pid_file = tmp_path / "holder.pid"
    holder = f'setsid sleep 60 &\necho $! > "{pid_file}"\n' if holds_output else ""
    script = tmp_path / "ffprobe"
    script.write_text(f"#!/bin/sh\n{holder}exec sleep 60\n")
    script.chmod(0o755)
    started: list[subprocess.Popen] = []
    real_popen = subprocess.Popen

    def popen(*args, **kwargs):
        started.append(real_popen(*args, **kwargs))
        # On a loaded runner the shell may not have written the pid yet: the timeout must start after it has.
        if holds_output:
            wait_for(
                lambda: pid_file.exists() and pid_file.read_text().strip(),
                timeout=30,
                what="the fake ffprobe to write its pid file",
            )
        return started[-1]

    monkeypatch.setattr("media_preview_generator.media.ffprobe.subprocess.Popen", popen)
    began = time.monotonic()
    try:
        with pytest.raises(ProbeTimeoutError):
            probe_media(str(tmp_path / "a.mkv"), ffprobe=str(script), timeout_s=0.2)
        elapsed = time.monotonic() - began
        (proc,) = started
        assert (proc.returncode is None) is holds_output  # handed to the reaper, or collected here
    finally:
        if holds_output:
            os.kill(int(pid_file.read_text()), signal.SIGKILL)
    assert elapsed < 0.5 + 0.5 + 3.0  # bounded, not the 60 s the pipe is held
    for reaper in [t for t in threading.enumerate() if t.name == "ffprobe-reaper"]:
        reaper.join(10)
    assert proc.returncode == -signal.SIGKILL  # the reaper collects it once it lets go: no zombie


def test_invalid_json_raises():
    with patch(RUN, return_value=_proc(stdout="not json")):
        with pytest.raises(ProbeError):
            probe_media("/m/a.mkv", ffprobe="ffprobe")


def test_ffprobe_path_prefers_sibling_of_ffmpeg(tmp_path):
    ffmpeg = tmp_path / "ffmpeg"
    ffprobe = tmp_path / "ffprobe"
    ffmpeg.write_text("")
    ffprobe.write_text("")
    ffprobe.chmod(0o755)
    assert ffprobe_path_for(str(ffmpeg)) == str(ffprobe)


def test_ffprobe_path_falls_back_to_path_lookup(tmp_path):
    with patch("media_preview_generator.media.ffprobe.shutil.which", return_value="/usr/bin/ffprobe"):
        assert ffprobe_path_for(str(tmp_path / "ffmpeg")) == "/usr/bin/ffprobe"
        assert ffprobe_path_for(None) == "/usr/bin/ffprobe"


def test_ffprobe_path_skips_non_executable_sibling(tmp_path):
    ffmpeg = tmp_path / "ffmpeg"
    ffprobe = tmp_path / "ffprobe"
    ffmpeg.write_text("")
    ffprobe.write_text("")
    ffprobe.chmod(0o644)  # a sibling file that exists but isn't runnable must not be trusted
    with patch("media_preview_generator.media.ffprobe.shutil.which", return_value="/usr/bin/ffprobe"):
        assert ffprobe_path_for(str(ffmpeg)) == "/usr/bin/ffprobe"


def test_ms_rounds_to_nearest_instead_of_truncating():
    # 1.0009 * 1000 = 1000.9: round -> 1001, truncation -> 1000. Ties matter for BIF timestamps.
    with patch(RUN, return_value=_ok({"format": {"duration": "1.0009"}, "chapters": []})):
        assert probe_media("/m/a.mkv", ffprobe="ffprobe").duration_ms == 1001


def test_nonzero_returncode_raises_even_when_stdout_is_valid_json():
    payload = json.dumps({"format": {}, "chapters": []})
    ret = _proc(returncode=1, stdout=payload, stderr="Invalid data found when processing input")
    with patch(RUN, return_value=ret):
        with pytest.raises(ProbeError):
            probe_media("/m/a.mkv", ffprobe="ffprobe")


def test_nonzero_returncode_error_message_includes_path():
    ret = _proc(returncode=1, stderr="broken")
    with patch(RUN, return_value=ret):
        with pytest.raises(ProbeError, match=r"/m/a\.mkv"):
            probe_media("/m/a.mkv", ffprobe="ffprobe")


def test_probe_error_message_truncates_huge_stderr():
    huge = "x" * 5000
    ret = _proc(returncode=1, stderr=huge)
    with patch(RUN, return_value=ret):
        with pytest.raises(ProbeError) as exc_info:
            probe_media("/m/a.mkv", ffprobe="ffprobe")
    assert huge not in str(exc_info.value)
    assert len(str(exc_info.value)) < 400


def test_duration_non_numeric_string_is_none():
    with patch(RUN, return_value=_ok({"format": {"duration": "abc"}, "chapters": []})):
        assert probe_media("/m/a.mkv", ffprobe="ffprobe").duration_ms is None


def test_duration_inf_is_none():
    with patch(RUN, return_value=_ok({"format": {"duration": "inf"}, "chapters": []})):
        assert probe_media("/m/a.mkv", ffprobe="ffprobe").duration_ms is None


def test_non_dict_json_raises():
    with patch(RUN, return_value=_proc(stdout="[]")):
        with pytest.raises(ProbeError):
            probe_media("/m/a.mkv", ffprobe="ffprobe")


def test_chapters_key_absent_defaults_to_no_chapters():
    with patch(RUN, return_value=_ok({"format": {"duration": "10.0"}})):
        probe = probe_media("/m/a.mkv", ffprobe="ffprobe")
    assert probe.chapters == ()


def test_format_key_absent_duration_is_none():
    with patch(RUN, return_value=_ok({"chapters": []})):
        assert probe_media("/m/a.mkv", ffprobe="ffprobe").duration_ms is None


def test_chapter_with_missing_start_time_is_skipped():
    payload = {"format": {"duration": "10.0"}, "chapters": [{"end_time": "5.0", "tags": {"title": "Bad"}}]}
    with patch(RUN, return_value=_ok(payload)):
        probe = probe_media("/m/a.mkv", ffprobe="ffprobe")
    assert probe.chapters == ()


def test_ffprobe_path_returns_literal_when_which_finds_nothing():
    with patch("media_preview_generator.media.ffprobe.shutil.which", return_value=None):
        assert ffprobe_path_for(None) == "ffprobe"


def test_ffprobe_path_skips_directory_named_ffprobe(tmp_path):
    ffmpeg = tmp_path / "ffmpeg"
    ffmpeg.write_text("")
    (tmp_path / "ffprobe").mkdir()  # a directory, not a binary -- os.access(X_OK) alone would pass this
    with patch("media_preview_generator.media.ffprobe.shutil.which", return_value="/usr/bin/ffprobe"):
        assert ffprobe_path_for(str(ffmpeg)) == "/usr/bin/ffprobe"


class _Proc:
    """A killed process that lets go of its pipes only once ``released`` is set."""

    def __init__(self, released: bool):
        self.released = threading.Event()
        if released:
            self.released.set()
        self.killed = False
        self.waits: list[float | None] = []

    def kill(self):
        self.killed = True

    def communicate(self, timeout=None):
        self.waits.append(timeout)
        if not self.released.wait(timeout):
            raise subprocess.TimeoutExpired("ffprobe", timeout)
        return "", ""


def test_a_process_that_exits_when_killed_is_collected_here(loguru_caplog):
    proc = _Proc(released=True)
    assert kill_and_collect(proc, what="ffprobe reading a.mkv", reaper_name="test-reaper") is True
    assert proc.killed and proc.waits == [bounded_process.KILL_WAIT_S]
    assert ffprobe_mod.stuck_processes("test-reaper") == 0  # never counted: nothing was handed on
    assert "still holds its output" not in loguru_caplog.text


def _join_reapers(name):
    for reaper in [t for t in threading.enumerate() if t.name == name]:
        reaper.join(5)


def test_a_process_that_holds_its_output_is_counted_until_a_reaper_collects_it(loguru_caplog):
    proc = _Proc(released=False)
    assert kill_and_collect(proc, what="ffprobe reading a.mkv", reaper_name="test-reaper", wait_s=0.05) is False
    assert proc.killed and proc.waits[0] == 0.05
    assert "ffprobe reading a.mkv still holds its output after being stopped" in loguru_caplog.text
    time.sleep(0.05)
    assert ffprobe_mod.stuck_processes("test-reaper") == 1  # still stuck: not collected yet
    assert ffprobe_mod.stuck_processes("other-reaper") == 0  # counted per reaper
    proc.released.set()  # the stalled read returns
    _join_reapers("test-reaper")
    assert ffprobe_mod.stuck_processes("test-reaper") == 0
    assert proc.waits[-1] is None  # the reaper, and only the reaper, waits without a limit


def test_a_reaper_that_cant_start_leaves_nothing_counted(loguru_caplog, monkeypatch):
    # Nothing would ever collect the process, so nothing could count it down: counted, it would block that kind of
    # process for the rest of the app's run.
    def no_thread(*args, **kwargs):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(bounded_process.threading.Thread, "start", no_thread)
    proc = _Proc(released=False)
    assert kill_and_collect(proc, what="ffprobe reading a.mkv", reaper_name="test-reaper", wait_s=0.05) is False
    assert ffprobe_mod.stuck_processes("test-reaper") == 0
    assert "Couldn't start a thread to collect ffprobe reading a.mkv: can't start new thread" in loguru_caplog.text


def test_two_stuck_ffprobes_keep_a_third_from_starting(monkeypatch):
    # A mount that answers stat but not reads: each timed-out ffprobe hands its caller back and stays stuck. Without a
    # limit every caller (a check thread per file, a season member, a worker's start-time probe) would leave another.
    monkeypatch.setattr(bounded_process, "KILL_WAIT_S", 0.05)
    started: list[_Proc] = []

    def popen(*args, **kwargs):
        started.append(_Proc(released=False))
        return started[-1]

    monkeypatch.setattr("media_preview_generator.media.ffprobe.subprocess.Popen", popen)
    try:
        for name in ("a.mkv", "b.mkv"):
            with pytest.raises(ProbeTimeoutError):
                probe_media(f"/m/{name}", ffprobe="ffprobe", timeout_s=0.05)
        assert ffprobe_mod.stuck_processes(ffprobe_mod.FFPROBE_REAPER) == 2
        with pytest.raises(ProbeStalledError, match="2 earlier ffprobes are still stuck") as caught:
            probe_media("/m/c.mkv", ffprobe="ffprobe", timeout_s=0.05)
        assert isinstance(caught.value, ProbeError) and not isinstance(caught.value, ProbeTimeoutError)
        assert len(started) == 2  # no ffprobe started for the third file
        started[0].released.set()  # one stall ends
        wait_for(lambda: ffprobe_mod.stuck_processes(ffprobe_mod.FFPROBE_REAPER) == 1, what="one stuck ffprobe")
        monkeypatch.setattr("media_preview_generator.media.ffprobe.subprocess.Popen", lambda *a, **k: _ok({}))
        assert probe_media("/m/c.mkv", ffprobe="ffprobe").duration_ms is None  # room again: it runs
    finally:
        for proc in started:
            proc.released.set()
        _join_reapers(ffprobe_mod.FFPROBE_REAPER)


class TestVideoPackets:
    def test_reads_the_codec_and_first_packets_of_the_main_video_stream_only(self):
        payload = {"packets": [{"pts_time": "0.000000", "flags": "K__"}, {"pts_time": "0.041667", "flags": "___"},
                               {"pts_time": "N/A", "flags": "K_D"}, {"flags": "K__"}, {"pts_time": "0.125000"}],
                   "programs": [], "streams": [{"codec_name": "vp9", "pix_fmt": "yuv420p10le"}]}  # fmt: skip
        proc = _ok(payload)
        with patch(RUN, return_value=proc) as run:
            probed = video_packets("/m/a.webm", ffprobe="/usr/bin/ffprobe", packets=24)
        args, kwargs = run.call_args
        # V, not v: cover art is a single-picture video stream. From the start of the file, headers only; the codec
        # and pixel format come from the same ffprobe, so the keyframe pass costs no second process per file.
        assert args[0] == ["/usr/bin/ffprobe", "-v", "error", "-select_streams", "V:0", "-read_intervals", "%+#24",
                           "-show_entries", "packet=pts_time,flags:stream=codec_name,pix_fmt:stream_side_data=displaymatrix",
                           "-of", "json", "/m/a.webm"]  # fmt: skip
        assert kwargs == {
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "encoding": "utf-8",
            "errors": "replace",
        }
        assert proc.communicate.call_args.kwargs == {"timeout": 60.0}
        assert probed == VideoPackets("vp9", (VideoPacket(0.0, True), VideoPacket(0.041667, False),
                                              VideoPacket(None, True), VideoPacket(None, True),
                                              VideoPacket(0.125, False)), "yuv420p10le")  # fmt: skip

    def test_the_count_and_the_timeout_are_the_callers(self):
        proc = _ok({"packets": []})
        with patch(RUN, return_value=proc) as run:
            video_packets("/m/a.mkv", ffprobe="ffprobe", packets=7, timeout_s=12.5)
        assert run.call_args.args[0][6] == "%+#7"
        assert proc.communicate.call_args.kwargs == {"timeout": 12.5}

    @pytest.mark.parametrize(
        "stdout", ['{"packets": [], "streams": []}', '{"packets": []}', "{\n\n}"], ids=["empty-lists", "no-streams", "no-lists"]
    )  # fmt: skip
    def test_a_file_without_video_has_no_codec_and_no_packets(self, stdout):
        with patch(RUN, return_value=_proc(stdout=stdout)):
            assert video_packets("/m/a.m4a", ffprobe="ffprobe", packets=24) == VideoPackets(None, ())

    @pytest.mark.parametrize(
        ("side_data", "turned"),
        [([{"displaymatrix": TURNED_90}], True), ([{"displaymatrix": MIRRORED}], True),
         ([{"displaymatrix": AS_STORED}], False), ([], False), (None, False)],
        ids=["turned", "mirrored", "identity", "empty", "none"],
    )  # fmt: skip
    def test_the_stream_says_whether_ffmpeg_shows_it_turned(self, side_data, turned):
        payload = {
            "packets": [],
            "streams": [{"codec_name": "h264", "pix_fmt": "yuv420p", "side_data_list": side_data}],
        }
        with patch(RUN, return_value=_ok(payload)):
            assert video_packets("/m/a.mkv", ffprobe="ffprobe", packets=1) == VideoPackets(
                "h264", (), "yuv420p", turned
            )

    @pytest.mark.parametrize("value", ["", None, 7, ["yuv420p"]], ids=["empty", "null", "number", "list"])
    def test_a_pixel_format_that_isnt_a_name_is_none(self, value):
        payload = {"packets": [], "streams": [{"codec_name": "h264", "pix_fmt": value}]}
        with patch(RUN, return_value=_ok(payload)):
            assert video_packets("/m/a.mkv", ffprobe="ffprobe", packets=1) == VideoPackets("h264", (), None)

    @pytest.mark.parametrize("value", ["", None, 7, ["vp9"]], ids=["empty", "null", "number", "list"])
    def test_a_codec_name_that_isnt_a_name_is_none(self, value):
        payload = {"packets": [{"pts_time": "0.0", "flags": "K__"}], "streams": [{"codec_name": value}]}
        with patch(RUN, return_value=_ok(payload)):
            assert video_packets("/m/a.mkv", ffprobe="ffprobe", packets=1) == VideoPackets(
                None, (VideoPacket(0.0, True),)
            )

    @pytest.mark.parametrize("value", ["inf", "nan", "-inf", "", None, [1]])
    def test_a_time_that_isnt_a_finite_number_is_none(self, value):
        with patch(RUN, return_value=_ok({"packets": [{"pts_time": value, "flags": "K__"}]})):
            assert video_packets("/m/a.mkv", ffprobe="ffprobe", packets=1).packets == (VideoPacket(None, True),)

    @pytest.mark.parametrize(
        "stdout",
        ["not json", "[]", '{"packets": {}}', '{"packets": ["K__"]}', '{"packets": null}',
         '{"packets": [], "streams": {}}', '{"packets": [], "streams": ["vp9"]}', '{"packets": [], "streams": null}'],
        ids=["invalid", "top-level-list", "packets-dict", "packet-not-a-dict", "packets-null", "streams-dict",
             "stream-not-a-dict", "streams-null"],
    )  # fmt: skip
    def test_anything_but_its_packet_list_is_a_probe_error(self, stdout):
        with patch(RUN, return_value=_proc(stdout=stdout)):
            with pytest.raises(ProbeError) as caught:
                video_packets("/m/a.mkv", ffprobe="ffprobe", packets=24)
        assert type(caught.value) is ProbeError

    def test_a_non_zero_exit_is_a_probe_error(self):
        with patch(RUN, return_value=_proc(returncode=1, stdout='{"packets": []}', stderr="Invalid data")):
            with pytest.raises(ProbeError, match="ffprobe exited 1 for /m/a.mkv: Invalid data") as caught:
                video_packets("/m/a.mkv", ffprobe="ffprobe", packets=24)
        assert type(caught.value) is ProbeError

    def test_a_timeout_kills_ffprobe_with_a_bounded_wait(self):
        proc = _proc()
        proc.communicate.side_effect = [subprocess.TimeoutExpired(cmd="ffprobe", timeout=30), ("", "")]
        with patch(RUN, return_value=proc):
            with pytest.raises(ProbeTimeoutError, match=r"^ffprobe didn't answer within 30 s "):
                video_packets("/m/a.mkv", ffprobe="ffprobe", packets=24, timeout_s=30.0)
        proc.kill.assert_called_once_with()
        assert proc.communicate.call_args.kwargs == {"timeout": bounded_process.KILL_WAIT_S}

    def test_none_is_started_while_earlier_ffprobes_are_stuck(self, monkeypatch):
        # The same cap as the duration probe's: they share the count of ffprobes left stuck on a stalled mount.
        monkeypatch.setitem(bounded_process._stuck, ffprobe_mod.FFPROBE_REAPER, ffprobe_mod.MAX_STUCK_PROCESSES)
        with patch(RUN) as run:
            with pytest.raises(ProbeStalledError, match="Not reading /m/a.mkv: 2 earlier ffprobes are still stuck"):
                video_packets("/m/a.mkv", ffprobe="ffprobe", packets=24)
            monkeypatch.setitem(bounded_process._stuck, ffprobe_mod.FFPROBE_REAPER, 0)
        run.assert_not_called()


class TestLastVideoTime:
    """How far a file's video can be read (a file cut short keeps its stated duration): its last packet's time."""

    def test_reads_the_main_video_streams_packets_from_where_its_told_to_the_end(self):
        payload = {"packets": [{"pts_time": "1630.125000"}, {"pts_time": "1630.208000"}, {"pts_time": "1630.167000"},
                               {"pts_time": "N/A"}, {}],
                   "format": {"start_time": "0.000000"}}  # fmt: skip
        proc = _ok(payload)
        with patch(RUN, return_value=proc) as run:
            end_s = last_video_time_s("/m/a.mkv", ffprobe="/usr/bin/ffprobe", from_s=2190.0, timeout_s=30.0)
        # The latest time, not the last packet's: B-frames come out of order.
        assert end_s == 1630.208
        assert run.call_args.args[0] == [
            "/usr/bin/ffprobe", "-v", "error", "-select_streams", "V:0", "-read_intervals", "2190.000%",
            "-show_entries", "packet=pts_time:format=start_time", "-of", "json=compact=1", "/m/a.mkv",
        ]  # fmt: skip
        assert proc.communicate.call_args.kwargs == {"timeout": 30.0}

    def test_the_read_stops_a_span_after_where_it_starts_when_given_one(self):
        with patch(RUN, return_value=_ok({"packets": [{"pts_time": "2195.5"}]})) as run:
            last_video_time_s("/m/a.mkv", ffprobe="ffprobe", from_s=2190.0, max_span_s=60.0)
        cmd = run.call_args.args[0]
        assert cmd[cmd.index("-read_intervals") + 1] == "2190.000%+60.000"

    def test_the_whole_file_is_read_without_a_start(self):
        with patch(RUN, return_value=_ok({"packets": [{"pts_time": "12.5"}]})) as run:
            assert last_video_time_s("/m/a.mp4", ffprobe="ffprobe", from_s=None) == 12.5
        assert "-read_intervals" not in run.call_args.args[0]

    def test_the_containers_start_time_is_taken_off(self):
        # A recording's PCR base: its packets read 30000 s in, but the file is 40 s long.
        payload = {"packets": [{"pts_time": "30039.900000"}], "format": {"start_time": "30000.000000"}}
        with patch(RUN, return_value=_ok(payload)):
            assert last_video_time_s("/m/a.ts", ffprobe="ffprobe", from_s=None) == pytest.approx(39.9)

    @pytest.mark.parametrize("stdout", ['{"packets": []}', "{}", '{"packets": [{"pts_time": "N/A"}]}'])
    def test_no_packet_with_a_time_is_none(self, stdout):
        with patch(RUN, return_value=_proc(stdout=stdout)):
            assert last_video_time_s("/m/a.mp4", ffprobe="ffprobe", from_s=2190.0) is None

    @pytest.mark.parametrize("stdout", ["not json", "[]", '{"packets": {}}', '{"packets": ["1.0"]}'])
    def test_anything_but_its_packet_list_is_a_probe_error(self, stdout):
        with patch(RUN, return_value=_proc(stdout=stdout)):
            with pytest.raises(ProbeError) as caught:
                last_video_time_s("/m/a.mkv", ffprobe="ffprobe", from_s=2190.0)
        assert type(caught.value) is ProbeError


class TestStreamStarts:
    """The container's and the first audio stream's start times, whether there's a picture, and the picture's pixel
    format (season audio's end-picture check)."""

    @staticmethod
    def _payload(fmt_start, *streams):
        return {
            "streams": [
                {"codec_type": kind, "start_time": start, "disposition": {"attached_pic": int(cover)}, **extra}
                for kind, start, cover, *more in streams
                for extra in [more[0] if more else {}]
            ],
            "format": {"start_time": fmt_start},
        }

    def test_reads_only_the_headers(self):
        video = ("video", "0.000000", False, {"pix_fmt": "yuv420p"})
        proc = _ok(self._payload("0.000000", video, ("audio", "0.976000", False)))
        with patch(RUN, return_value=proc) as run:
            starts = ffprobe_mod.stream_starts("/m/a.mkv", ffprobe="ffprobe", timeout_s=30.0)
        assert run.call_args.args[0] == [
            "ffprobe", "-v", "error", "-show_entries",
            "format=start_time:stream=codec_type,start_time,pix_fmt:stream_disposition=attached_pic"
            ":stream_side_data=displaymatrix", "-of", "json", "/m/a.mkv",
        ]  # fmt: skip
        assert proc.communicate.call_args.kwargs == {"timeout": 30.0}
        assert starts == ffprobe_mod.StreamStarts(0.0, 0.976, True, "yuv420p")

    @pytest.mark.parametrize(
        ("streams", "pix_fmt"),
        [
            ([("video", "0.0", False, {"pix_fmt": "yuv420p10le"})], "yuv420p10le"),
            # Cover art first: the first stream that isn't one (ffprobe's V:0, the stream credit text probes too;
            # ffmpeg's own pick is by resolution and may differ, which a GPU decode survives by its CPU rerun).
            ([("video", "0.0", True, {"pix_fmt": "yuvj420p"}), ("video", "0.0", False, {"pix_fmt": "yuv420p"})],
             "yuv420p"),
            ([("video", "0.0", False, {"pix_fmt": "yuv420p"}), ("video", "0.0", False, {"pix_fmt": "yuv422p"})],
             "yuv420p"),
            ([("video", "0.0", False)], None),  # ffprobe named none
            ([("video", "0.0", False, {"pix_fmt": ""})], None),
            ([("video", "0.0", True, {"pix_fmt": "yuvj420p"}), ("audio", "0.0", False)], None),  # cover art only
            ([("audio", "0.0", False)], None),
        ],
        ids=["10-bit", "after-cover-art", "first-picture", "unnamed", "empty", "cover-art-only", "audio-only"],
    )  # fmt: skip
    def test_the_pixel_format_is_the_first_pictures(self, streams, pix_fmt):
        with patch(RUN, return_value=_ok(self._payload("0.0", *streams))):
            assert ffprobe_mod.stream_starts("/m/a.mkv", ffprobe="ffprobe").pix_fmt == pix_fmt

    @pytest.mark.parametrize(
        ("streams", "turned"),
        [([("video", "0.0", False, {"side_data_list": [{"displaymatrix": MIRRORED}]})], True),
         ([("video", "0.0", False, {"side_data_list": [{"displaymatrix": AS_STORED}]})], False),
         ([("video", "0.0", False)], False),
         # The cover art's matrix isn't the picture's.
         ([("video", "0.0", True, {"side_data_list": [{"displaymatrix": TURNED_90}]}), ("video", "0.0", False)], False),
         ([("audio", "0.0", False)], False)],
        ids=["mirrored", "identity", "no-matrix", "cover-art-turned", "audio-only"],
    )  # fmt: skip
    def test_the_picture_says_whether_ffmpeg_shows_it_turned(self, streams, turned):
        with patch(RUN, return_value=_ok(self._payload("0.0", *streams))):
            assert ffprobe_mod.stream_starts("/m/a.mkv", ffprobe="ffprobe").turned is turned

    @pytest.mark.parametrize(
        ("container", "audio", "offset"),
        [
            # An HBO Max release: the audio starts 0.976 s into the file, so a fingerprint's point 0 plays there.
            ("0.000000", "0.976000", 0.976),
            # The audio's start relative to the container's, not its raw timestamp.
            ("0.023000", "2.000000", 1.977),
            ("30000.0", "30001.5", 1.5),
            # Audio that starts with (or before) the container: point 0 is the file's start.
            ("0.000000", "-0.021000", 0.0),
            ("0.000000", None, 0.0),  # no audio stream
            (None, "N/A", 0.0),
        ],
        ids=["hmax-late-audio", "late-audio-in-a-late-container", "recording-base", "early-audio", "no-audio", "n/a"],
    )
    def test_the_audio_offset_is_where_the_first_audio_sample_plays(self, container, audio, offset):
        streams = [("video", "0.000000", False)] + ([("audio", audio, False)] if audio else [])
        with patch(RUN, return_value=_ok(self._payload(container, *streams))):
            assert ffprobe_mod.stream_starts("/m/a.mkv", ffprobe="ffprobe").audio_offset_s == pytest.approx(offset)

    def test_the_first_audio_stream_counts_whatever_comes_before_it(self):
        payload = self._payload(
            "0.0", ("video", "0.0", False), ("subtitle", "0.0", False), ("audio", "1.5", False), ("audio", "3.0", False)
        )
        with patch(RUN, return_value=_ok(payload)):
            assert ffprobe_mod.stream_starts("/m/a.mkv", ffprobe="ffprobe").audio_s == 1.5

    @pytest.mark.parametrize(
        ("streams", "has_video"),
        [
            ([("video", "0.0", False), ("audio", "0.0", False)], True),
            ([("video", "0.0", True), ("audio", "0.0", False)], False),  # cover art only
            ([("audio", "0.0", False)], False),
            ([("video", "0.0", True), ("video", "0.0", False)], True),
        ],
        ids=["picture", "cover-art-only", "audio-only", "cover-art-and-picture"],
    )
    def test_whether_there_is_a_picture_to_decode(self, streams, has_video):
        with patch(RUN, return_value=_ok(self._payload("0.0", *streams))):
            assert ffprobe_mod.stream_starts("/m/a.mkv", ffprobe="ffprobe").has_video is has_video

    @pytest.mark.parametrize("stdout", ["not json", "[]", '{"streams": "x"}'])
    def test_unreadable_output_is_a_probe_error(self, stdout):
        with patch(RUN, return_value=_proc(stdout=stdout)), pytest.raises(ProbeError):
            ffprobe_mod.stream_starts("/m/a.mkv", ffprobe="ffprobe")

    def test_a_timeout_is_a_probe_timeout(self):
        proc = _proc()
        proc.communicate.side_effect = [subprocess.TimeoutExpired("ffprobe", 30), ("", "")]
        with patch(RUN, return_value=proc), pytest.raises(ProbeTimeoutError):
            ffprobe_mod.stream_starts("/m/a.mkv", ffprobe="ffprobe", timeout_s=30.0)


def test_audio_streams_come_in_ffmpegs_order_of_preference():
    # ffmpeg's own pick: the default-flagged stream first, then the most channels, then file order.
    payload = {
        "streams": [
            {"index": 1, "codec_name": "aac", "channels": 2, "disposition": {"default": 0}},
            {"index": 2, "channels": 6, "disposition": {"default": 1}},  # no codec_name: ffprobe has no codec id
            {
                "index": 3,
                "codec_name": "eac3",
                "channels": 6,
                "disposition": {"default": 1},
                "tags": {"language": "eng"},
            },
            {"index": 4, "codec_name": "ac3", "channels": 6, "disposition": {"default": 0}},
            {"index": "5", "codec_name": "opus", "channels": 2},  # not ffprobe's shape: dropped
        ]
    }
    proc = _ok(payload)
    with patch(RUN, return_value=proc) as run:
        streams = ffprobe_mod.audio_streams("/m/a.mp4", ffprobe="ffprobe", timeout_s=30.0)
    assert [(s.index, s.codec, s.channels, s.language) for s in streams] == [
        (2, None, 6, None),
        (3, "eac3", 6, "eng"),
        (4, "ac3", 6, None),
        (1, "aac", 2, None),
    ]
    assert run.call_args.args[0] == [
        "ffprobe",
        "-v",
        "error",
        "-select_streams",
        "a",
        "-show_entries",
        "stream=index,codec_name,channels:stream_disposition=default:stream_tags=language",
        "-of",
        "json",
        "/m/a.mp4",
    ]
    assert proc.communicate.call_args.kwargs == {"timeout": 30.0}


def test_audio_streams_of_a_file_without_audio_is_empty():
    with patch(RUN, return_value=_ok({"streams": []})):
        assert ffprobe_mod.audio_streams("/m/a.mkv", ffprobe="ffprobe") == []


@pytest.mark.parametrize("stdout", ["not json", json.dumps([1]), json.dumps({"streams": {"index": 1}})])
def test_audio_streams_rejects_output_that_isnt_ffprobes(stdout):
    with patch(RUN, return_value=_proc(stdout=stdout)), pytest.raises(ProbeError):
        ffprobe_mod.audio_streams("/m/a.mkv", ffprobe="ffprobe")
