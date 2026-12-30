"""What MediaInfo and ffprobe say about a video file, and checks on the thumbnails' colours."""

import contextlib
import glob
import json
import os
import subprocess
import sys
import xml.etree.ElementTree as ET
from typing import Any, BinaryIO

from loguru import logger

from ..media.display_rotation import display_matrix, rotation_filter
from ..media.ffprobe import FFPROBE_REAPER, ffprobe_path_for
from ..subprocesses import bounded_process
from .hdr_detection import is_profile_5

try:
    from pymediainfo import MediaInfo as MediaInfoByName
except ImportError:
    logger.error(
        "The pymediainfo package is missing, so the app can't read video metadata and will exit. "
        "With the official Docker image this is a broken build; please report it. "
        "For local development, run: pip install pymediainfo"
    )
    sys.exit(1)


# How much of a file is read at once. A smaller read costs a turn at Python's lock more often: with other threads busy,
# at 64 KB a video of a few hundred megabytes took many seconds.
_READ_SIZE = 1 << 20


class _UntilUnreadable:
    """An open file that ends at the first spot that can't be read, as a file MediaInfo opens itself does: a bad sector
    costs the details after it, not the whole file."""

    def __init__(self, opened: BinaryIO) -> None:
        self._opened = opened
        self.seek, self.tell = opened.seek, opened.tell

    def read(self, size: int = -1) -> bytes:
        try:
            return self._opened.read(size)
        except OSError:
            return b""


class MediaInfo(MediaInfoByName):
    """MediaInfo that is given a file's bytes and never its name.

    Given a name, it follows the addresses in a playlist, over the network too, and a playlist in a library can be named
    like a video.
    """

    @classmethod
    def parse(cls, filename: str, **options: Any) -> "MediaInfo":  # type: ignore[override]  # paths only
        """Read a file's details; the options are pymediainfo's."""
        with open(filename, "rb") as opened:
            return super().parse(_UntilUnreadable(opened), buffer_size=_READ_SIZE, **options)


def _exit_without_mediainfo() -> None:
    """Stop the app or the node when pymediainfo can't load the MediaInfo library: every file would fail.

    Raises:
        SystemExit: The library is missing or can't be loaded.
    """
    if MediaInfo.can_parse():
        return
    if sys.platform == "darwin":
        install = "run: brew install media-info"
    elif sys.platform.startswith("linux"):
        install = (
            "run: sudo apt-get install mediainfo libmediainfo-dev (Ubuntu, Debian) or "
            "sudo dnf install mediainfo mediainfo-devel (Fedora, RHEL)"
        )
    else:
        install = "see https://mediaarea.net/en/MediaInfo/Download"
    logger.error(
        "The MediaInfo library is missing, so the app can't read video metadata and will exit. "
        "With the official Docker image this is a broken build; please report it. For local installs, {}",
        install,
    )
    sys.exit(1)


_exit_without_mediainfo()


def ffprobe_output(
    args: list[str], video_file: str, *, ffmpeg_path: str | None, timeout_s: float, what_for: str
) -> str | None:
    """What ffprobe prints about a file, or None when it can't say; never held up much past ``timeout_s``.

    One stuck in a read on a stalled mount is left to a reaper thread
    (:func:`~media_preview_generator.subprocesses.bounded_process.run_bounded`). Unlike the calls in ``ffprobe`` this
    starts one however many are stuck: their caller can put a file off, but a preview made without its answer lies on
    its side or has the wrong colors.

    Args:
        args: ffprobe's arguments, without ``-v`` and the file.
        video_file: The file.
        ffmpeg_path: The FFmpeg that decodes the file; the ffprobe beside it is used (``ffprobe_path_for``).
        timeout_s: How long ffprobe may take.
        what_for: What the answer is for, for the Debug log line that says there is none.

    Returns:
        Its standard output, or None when it is missing, failed or timed out.
    """
    # Every caller has an answer for "ffprobe can't say", so no failure to start or read it may fail the file.
    try:
        result = bounded_process.run_bounded(
            [ffprobe_path_for(ffmpeg_path), "-v", "error", *args, video_file],
            timeout=timeout_s,
            reaper_name=FFPROBE_REAPER,
            what=f"ffprobe reading {os.path.basename(video_file)}",
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except subprocess.TimeoutExpired:
        logger.debug("{}: ffprobe timed out after {}s for '{}'", what_for, timeout_s, video_file)
        return None
    except Exception as exc:
        logger.debug("{}: ffprobe could not run for '{}': {}: {}", what_for, video_file, type(exc).__name__, exc)
        return None
    if result.returncode != 0:
        said = (result.stderr or "").strip()[:200]
        logger.debug("{}: ffprobe exited {} for '{}': {}", what_for, result.returncode, video_file, said)
        return None
    return result.stdout


# NVDEC on a Pascal card (a Quadro P5000, driver 580) hands VP9 Profile 2 (10/12-bit) frames back at a quarter of their
# values and FFmpeg reports success, so every thumbnail is green with no red or blue: SDR comes out 0,130,0 and after
# HDR tone mapping red and blue stay under 50 while green never drops below 59. A pixel counts as green-only when red
# and blue are both at most _GREEN_ONLY_MAX_RED_BLUE and green leads them by _GREEN_ONLY_MIN_LEAD; such frames are 99.9%
# green-only. Of 7,900 real thumbnails one came to 98.8% and seven more passed 50%, all far apart, so the first, middle
# and last all have to be; a false alarm costs a CPU rerun.
_GREEN_ONLY_MAX_RED_BLUE = 64
_GREEN_ONLY_MIN_LEAD = 40
_GREEN_ONLY_SHARE = 0.98


def thumbnails_lost_their_colour(output_folder: str) -> bool:
    """Whether a run's thumbnails came out green-only, as a GPU decoder that lost the colours leaves them.

    Only the first, middle and last thumbnails are read, each at a quarter of its size: all three have to be, so real
    green footage (a forest, a green screen) never counts. A thumbnail that can't be read counts as not green-only.

    Args:
        output_folder: The run's folder of ``img-*.jpg`` thumbnails.

    Returns:
        True when every one read is green-only.
    """
    # Local: only this check needs them, and only once a GPU run has made thumbnails.
    import numpy as np
    from PIL import Image

    paths = sorted(glob.glob(os.path.join(glob.escape(output_folder), "img-*.jpg")))
    if not paths:
        return False
    for path in {paths[0], paths[len(paths) // 2], paths[-1]}:
        try:
            with Image.open(path) as image:
                image.draft("RGB", (image.width // 4, image.height // 4))
                rgb = np.asarray(image.convert("RGB"), dtype=np.int16)
        except (OSError, ValueError):
            return False
        red_or_blue = np.maximum(rgb[..., 0], rgb[..., 2])
        green_only = (red_or_blue <= _GREEN_ONLY_MAX_RED_BLUE) & (rgb[..., 1] >= red_or_blue + _GREEN_ONLY_MIN_LEAD)
        if green_only.mean() < _GREEN_ONLY_SHARE:
            return False
    return True


_FFPROBE_TRANSFER_TO_MEDIAINFO = {
    "smpte2084": "PQ",
    "arib-std-b67": "HLG",
    "bt709": "BT.709",
    "smpte170m": "BT.601",
    "bt470m": "BT.470 System M",
    "bt470bg": "BT.470 System B/G",
    "smpte240m": "SMPTE 240M",
    "iec61966-2-1": "sRGB/sYCC",
}
_FFPROBE_FALLBACK_TIMEOUT_S = 30


def _video_details_from_ffprobe(video_file: str, *, ffmpeg_path: str | None = None) -> dict[str, str]:
    """The length and HDR details of the first video stream, in MediaInfo's field names; empty if ffprobe can't say.

    Args:
        video_file: The file.
        ffmpeg_path: The configured FFmpeg, whose ffprobe is used.

    Returns:
        ``Duration`` (ms), ``Transfer_characteristics``, ``HDR_format`` (Dolby Vision) and ``HDR_Format_Profile``, for
        those the file declares.
    """
    answer = ffprobe_output(
        ["-select_streams", "V:0", "-show_streams", "-show_entries", "format=duration", "-of", "json"],
        video_file,
        ffmpeg_path=ffmpeg_path,
        timeout_s=_FFPROBE_FALLBACK_TIMEOUT_S,
        what_for="video details",
    )
    try:
        data = json.loads(answer or "{}")
        stream = data["streams"][0]
        # A Matroska stream states no length of its own; the container's is the file's longest track.
        length = stream.get("duration") or (data.get("format") or {}).get("duration")
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        return {}
    details: dict[str, str] = {}
    with contextlib.suppress(TypeError, ValueError):
        if length is not None:
            details["Duration"] = str(round(float(length) * 1000))
    # A curve not in the table (unknown, unspecified, bt2020-10, reserved...) counts as undeclared.
    transfer = _FFPROBE_TRANSFER_TO_MEDIAINFO.get(str(stream.get("color_transfer")))
    for side_data in stream.get("side_data_list") or []:
        if "dv_profile" in side_data:
            details["HDR_format"] = "Dolby Vision"
            try:
                prefix = "dav1" if stream.get("codec_name") == "av1" else "dvhe"
                details["HDR_Format_Profile"] = f"{prefix}.{int(side_data['dv_profile']):02d}"
            except (TypeError, ValueError):
                pass
            # The stream's own curve wins: a Dolby Vision record on a BT.709 stream is SDR.  Only a stream that
            # declares none falls back on the record: Profile 5 (id 0) has no base layer, so no transfer.
            if transfer is None:
                transfer = {1: "PQ", 4: "HLG"}.get(side_data.get("dv_bl_signal_compatibility_id"))
    if transfer:
        details["Transfer_characteristics"] = transfer
    return details


def _keep_declared_colours(track: Any) -> None:
    """Give a Dolby Vision Profile 5 track only the colours its video declares.

    A newer MediaInfo (26.12) answers PQ for every Profile 5 file, from its Dolby Vision record. The app tells a true
    one, whose picture isn't PQ, from a mislabelled HDR10 one by what the video itself declares: without this a true one
    takes the HDR10 path and its thumbnails come out green and purple.
    """
    if not is_profile_5(getattr(track, "hdr_format_profile", None)):
        return
    # pymediainfo spells the field "color" and the notes on it "colour".
    for field, notes in (
        ("transfer_characteristics", "transfer_characteristics"),
        ("matrix_coefficients", "matrix_coefficients"),
        ("color_primaries", "colour_primaries"),
    ):
        if getattr(track, f"{notes}_source", None) == "Container":
            setattr(track, field, getattr(track, f"{notes}_original", None))


def read_media_info(video_file: str, *, ffmpeg_path: str | None = None, **parse_options: Any) -> MediaInfo:
    """The file's details as MediaInfo reads them; a file it can't read gets its length and HDR details from ffprobe,
    and one warning. A Dolby Vision Profile 5 track keeps only the colours its video declares.

    MediaInfo copies a tag into its XML as it is, so a title holding U+FFFF makes the XML unreadable and pymediainfo
    raises ``ParseError``. FFmpeg reads the file fine, so it is processed on what ffprobe says about its HDR (an HDR
    file is still tone mapped) and its length (its keyframes are sampled, not read from the whole file) rather than
    failed over a tag.

    Args:
        video_file: The file.
        ffmpeg_path: The configured FFmpeg, whose ffprobe is used; None for the one on PATH.
        **parse_options: Passed on to ``MediaInfo.parse`` (``parse_speed``).

    Returns:
        The file's details, or a video track holding ffprobe's when MediaInfo's answer can't be read.

    Raises:
        OSError: The file is missing or can't be opened, or the MediaInfo library can't be loaded.
    """
    try:
        media_info = MediaInfo.parse(video_file, **parse_options)
    except ET.ParseError as exc:
        logger.warning(
            "MediaInfo couldn't read the details of {} ({}); using what ffprobe says about its length and HDR.",
            video_file,
            exc,
        )
        details = _video_details_from_ffprobe(video_file, ffmpeg_path=ffmpeg_path)
        fields = "".join(f"<{name}>{value}</{name}>" for name, value in details.items())
        return MediaInfo(f'<Mediainfo><File><track type="Video">{fields}</track></File></Mediainfo>')
    for track in media_info.video_tracks:
        _keep_declared_colours(track)
    return media_info


def display_turn(video_file: str, *, ffmpeg_path: str | None = None) -> str | None:
    """The filters that show the first video stream's frames as FFmpeg shows them on the CPU, from its display matrix
    (a phone's portrait video stored landscape is turned a quarter; a selfie video may be mirrored too).

    Read from ffprobe, not MediaInfo: MediaInfo reads the angle from MP4 and MOV but not from Matroska, and reads a
    mirrored stream as a turn (a mirror image as upside down).

    Args:
        video_file: The file.
        ffmpeg_path: The configured FFmpeg, whose ffprobe is used.

    Returns:
        The filters (:func:`display_rotation.rotation_filter`), or None for a stream shown as stored or one ffprobe
        can't read.
    """
    answer = ffprobe_output(
        ["-select_streams", "V:0", "-show_entries", "stream_side_data=displaymatrix", "-of", "json"],
        video_file,
        ffmpeg_path=ffmpeg_path,
        timeout_s=_FFPROBE_FALLBACK_TIMEOUT_S,
        what_for="display turn",
    )
    try:
        streams = json.loads(answer or "{}").get("streams") or [{}]
        return rotation_filter(display_matrix(streams[0]))
    except (ValueError, AttributeError, TypeError) as exc:
        logger.debug("Couldn't read how {} is shown turned, so it is taken as stored: {}", video_file, exc)
        return None


def is_greyscale_h264(media_info: MediaInfo) -> bool:
    """Whether the video is H.264 in greyscale (4:0:0), as MediaInfo reads it before FFmpeg runs (FFmpeg lists it as
    4:2:0). Intro & Credits frames check it too (``markers.credits.frames``).

    Args:
        media_info: The file's ``MediaInfo.parse`` result.

    Returns:
        True for an AVC video track whose colour space is luma only.
    """
    tracks = media_info.video_tracks
    return bool(tracks) and tracks[0].format == "AVC" and tracks[0].color_space == "Y"


_MPEG4_PART2_CODEC_IDS = frozenset({"XVID", "DIVX", "DX50", "FMP4"})
# MS-MPEG4 (DivX 3 and Microsoft's own v1 to v3) is not MPEG-4 Part 2, though MediaInfo can name it the same.
_MS_MPEG4_CODEC_IDS = frozenset({"DIV1", "DIV2", "DIV3", "DIV4", "MPG4", "MP41", "MP42", "MP43", "COL0", "COL1"})


def is_avi_container(media_info: MediaInfo) -> bool:
    """Whether MediaInfo reads the file's container as AVI.

    MediaInfo names an OpenDML (large) AVI ``AVI`` too and lists OpenDML in its format profile, so it matches.
    A variant this misses only leaves low_delay and the DTS fallback off, which is the behaviour without them.
    """
    return any(track.format == "AVI" for track in getattr(media_info, "general_tracks", ()))


def has_steady_frame_rate(media_info: MediaInfo) -> bool:
    """Whether the video is known to show at least 10 frames a second throughout, as films and episodes do.

    In a slideshow or screen recording, a frame no other frame is predicted from can stay on screen for seconds, so
    leaving it out would repeat the thumbnail before it.

    Args:
        media_info: The file's ``MediaInfo.parse`` result.
    """
    tracks = media_info.video_tracks
    if not tracks or tracks[0].frame_rate_mode == "VFR":
        return False
    try:
        return float(tracks[0].frame_rate) >= 10
    except (TypeError, ValueError):
        return False


def is_mpeg4_part2(media_info: MediaInfo) -> bool:
    """Whether the video is MPEG-4 Part 2 (Xvid, DivX), as MediaInfo reads it.

    MediaInfo names the format ``MPEG-4 Visual`` on most such files but leaves the
    FourCC (``xvid``) as the format on some, so the codec ID is checked too. MS-MPEG4
    (DivX 3, ``DIV3`` and ``MP43``) is not MPEG-4 Part 2 and is excluded.

    Args:
        media_info: The file's ``MediaInfo.parse`` result.

    Returns:
        True when the first video track is MPEG-4 Part 2.
    """
    tracks = media_info.video_tracks
    if not tracks:
        return False
    track = tracks[0]
    codec_id = str(track.codec_id or "").upper()
    if codec_id in _MS_MPEG4_CODEC_IDS:
        return False
    return track.format == "MPEG-4 Visual" or codec_id in _MPEG4_PART2_CODEC_IDS
