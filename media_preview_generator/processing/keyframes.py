"""How far apart a video's keyframes are, and whether the thumbnails of a run cover the video."""

import glob
import hashlib
import os
from collections.abc import Callable

from loguru import logger

from ..config import Config
from ..media.ffprobe import ProbeError, ffprobe_path_for, last_video_time_s
from ..media.media_length import is_cut_short
from . import media_details

# Issue #238 / #256 — how many byte-identical thumbnails we tolerate before
# the keyframe-only fast path is considered unsafe. Keyframe spacing is rarely
# an exact multiple of the thumbnail interval, so a file whose keyframes sit a
# hair beyond the interval (e.g. 10.4s keyframes at a 10s interval) produces a
# small fraction of repeated frames. The duplicate fraction is ~(1 - interval
# / gap), so tolerating 6% lets the fast path absorb gaps up to interval / 0.94
# (~6.4% over) instead of slow-decoding the whole file over a rounding error.
# The same value drives the post-extract duplicate check so the up-front probe
# and the safety net agree on what "too many duplicates" means.
KEYFRAME_DUPLICATE_TOLERANCE = 0.06

# Discussion #283 — the keyframe probe samples the file instead of scanning it
# end to end.  ``ffprobe -show_entries packet`` has to demux every byte of the
# container to reach the video packets (measured: 18.1 GB read on an 18.2 GB
# MKV), so the old full-file scan cost a complete extra read of every file
# before any work started — 13 s on fast local storage, and past the 120 s
# timeout on a large file over slower storage, at which point the probe
# returned "no verdict" and the caller slow-decoded a file whose keyframes
# were perfectly fine.
#
# Seeking to a handful of windows spread through the runtime answers the same
# question from a fraction of the bytes (measured on the same 18 GB file:
# 0.33 s vs 7.2 s warm / 13 s cold, identical 2.00 s max-gap verdict).
#
# Sampling can miss a sparse stretch that a full scan would have caught; that
# residual is what the post-extract duplicate check exists for (it re-runs the
# file past the keyframes when the output is duplicate-heavy), so a miss
# costs one wasted fast pass rather than a wrong BIF.
KEYFRAME_PROBE_WINDOWS = 12

# Each window must be long enough that a *compliant* file (gap <= gap_limit)
# is guaranteed at least two keyframes inside it — otherwise a window holding
# one keyframe would be ambiguous between "sparse file" and "window too short",
# and the sparse rule in _max_gap_within_windows would misfire.  3x the limit
# gives that margin with room to spare; the floor covers very short intervals.
#
# Deliberately uncapped.  A clamp at 60 s would break
# the guarantee for large intervals: the probe can never report a gap above
# ``window_len``, so at interval >= 57 (gap_limit 60.6) the fast path could not
# be denied for *any* file, and from interval >= 29 a compliant file could land
# a single keyframe in a window and be falsely slow-decoded.  A long interval
# means long windows; the runtime guard below is what keeps the read bounded,
# by falling back to a full scan when the windows aren't a small slice of it.
KEYFRAME_PROBE_WINDOW_FACTOR = 3.0
KEYFRAME_PROBE_WINDOW_MIN_S = 15.0

# Containers whose seek lands on the keyframe at or before each window start,
# and whose -read_intervals output includes that keyframe.  In those, every
# window opens on a keyframe, so a window just over one gap_limit long already
# holds a second keyframe for a compliant file and 1.5x keeps the two-keyframes-per-window
# guarantee described above with half the read.  The names are MediaInfo's General ``Format``.
# Others keep the 3x window: MPEG-TS seeks to a timestamp, not a keyframe
# (checked against real files), and the rest are untested.  WebM shares the
# Matroska demuxer.  MP4 and MOV files are both MPEG-4 to an older MediaInfo,
# which a node can have installed.
KEYFRAME_PROBE_ANCHORED_FORMATS = frozenset({"Matroska", "WebM", "MP4", "QuickTime", "MPEG-4", "AVI"})
KEYFRAME_PROBE_ANCHORED_WINDOW_FACTOR = 1.5
# Halved windows sample less of the file, so a sparse stretch is a little more
# likely to slip through; that costs one keyframe pass, because the duplicate
# check then reruns the file with a full decode.

# Sampling requires the *jumps between* windows to be clearly longer than a
# window, so _max_gap_within_windows can tell a boundary from a keyframe gap.
# Windows sit ``duration / (WINDOWS + 1)`` apart, so demanding a runtime of
# ``window_len * (WINDOWS + 1) * MIN_SPACING_FACTOR`` puts the spacing at
# 2.5x a window and the jump at 1.5x — comfortably above the split threshold.
# Below that the windows crowd together, adjacent ones merge into one cluster,
# and their boundary jump gets measured as a keyframe gap (a 13-minute file at
# the default 10 s interval reported a 30 s gap and slow-decoded — precisely
# the #283 symptom this change exists to remove).
KEYFRAME_PROBE_MIN_SPACING_FACTOR = 2.5

# An anchored window starts on the keyframe before its nominal start, up to one
# gap_limit early, so the jump to the previous window's last keyframe shrinks by
# that much.  The split needs ``spacing > 2 * window + gap_limit``, which with
# the 1.5x window (gap_limit = window / 1.5) is 2.67 windows, so 3 keeps a
# margin (_keyframe_probe_min_spacing adds a rounded term for ffprobe's whole-second
# starts and lengths, which matters at a 1 s interval).
KEYFRAME_PROBE_ANCHORED_MIN_SPACING_FACTOR = 3.0

# A run that ended on the file (exited non-zero on its own, or crashed; not stopped from outside) is published once it
# wrote this share of the frames the file's duration asks for. Two things put a complete run just under 100%: the
# container's duration can run a few seconds past the video stream's (so fewer frames exist than the duration
# implies), and some decoders report an error on damaged or cut packets at the very end of the file after decoding
# everything before them. The trade-off: such a GPU run publishes without falling back to the CPU even when up to 5%
# of the tail is missing.
PUBLISH_MIN_FRAME_RATIO = 0.95


def video_duration_seconds(media_info) -> float | None:
    """Runtime of the first video track in seconds, or ``None`` when
    MediaInfo didn't report a usable duration.

    MediaInfo reports milliseconds, and returns it as a str on some builds —
    hence the float() rather than trusting the attribute's type.
    """
    try:
        tracks = getattr(media_info, "video_tracks", None) or []
        duration_ms = float(getattr(tracks[0], "duration", 0) or 0) if tracks else 0.0
    except (TypeError, ValueError, IndexError):
        return None
    return duration_ms / 1000.0 if duration_ms > 0 else None


def expected_frame_count(media_info, interval: float) -> float | None:
    """How many thumbnails a complete run writes: the runtime over the thumbnail interval.

    Args:
        media_info: The file's parsed MediaInfo.
        interval: Seconds between thumbnails.

    Returns:
        The expected count, or ``None`` when the runtime is unknown.
    """
    duration_s = video_duration_seconds(media_info)
    if duration_s is None or interval <= 0:
        return None
    return duration_s / interval


def fast_pass_came_up_short(written: int, expected_frames: float | None) -> bool:
    """Whether a quick decode (keyframes only, or with packets left out) that exited 0 wrote too few thumbnails to
    publish (issue #445).

    Short means under ``PUBLISH_MIN_FRAME_RATIO`` of the expected count *and* more than two thumbnails missing: a
    complete fast pass can end a thumbnail or two early (its last keyframe sits before the end), which on a short clip
    is a large share but no reason to decode it again. With no known runtime only one thumbnail or none counts as
    short: a clip that really is shorter than the interval then costs one cheap full decode.

    Args:
        written: Thumbnails the pass wrote.
        expected_frames: Thumbnails the runtime asks for, or ``None`` when the runtime is unknown.

    Returns:
        True when the file should be decoded again in full.
    """
    if not expected_frames:
        return written <= 1
    return written < expected_frames * PUBLISH_MIN_FRAME_RATIO and expected_frames - written > 2


#: The keyframe probe reads the whole file where it can't sample it, so it gets longer than any other. Past this the
#: storage stalled, and the file is decoded in full.
KEYFRAME_PROBE_TIMEOUT_S = 120
#: The end-of-file probe only picks which warning to log, so it gets far less
#: time than the keyframe probe: a stalled read falls back to the generic
#: warning instead of holding a worker. Measured cost is 0.3-5 s.
END_PROBE_TIMEOUT_S = 30


def _probe_video_end_seconds(
    video_file: str, stated_duration_s: float, *, ffmpeg_path: str | None = None
) -> float | None:
    """Return where the file's video really ends, in seconds from its start.

    Seeks to just before the runtime the file states and reads on to the end
    of the file. A complete file answers with packets up to that runtime. A
    file cut short — an interrupted download or copy keeps the header, and
    with it the full runtime — has nothing past the cut, so the read returns
    the last packets before it (measured on a 42 min remux cut at 1.2 GB:
    packets end at 10.5 min, 2.4 s to probe).

    Args:
        video_file: Path to the media file.
        stated_duration_s: The runtime the file claims, in seconds.
        ffmpeg_path: The configured FFmpeg, whose ffprobe is used.

    Returns:
        Seconds from the start of the file to its last video packet, or
        ``None`` when ffprobe gives no usable answer.
    """
    try:
        return last_video_time_s(
            video_file,
            ffprobe=ffprobe_path_for(ffmpeg_path),
            from_s=max(0.0, stated_duration_s - 10),
            timeout_s=END_PROBE_TIMEOUT_S,
        )
    except ProbeError as exc:
        logger.debug("end-probe: {}", exc)
        return None


def warn_if_frame_count_disagrees_with_duration(
    video_file: str,
    output_folder: str,
    image_count: int,
    media_info,
    config: Config,
    cut_short_callback: Callable[[float], None] | None = None,
) -> None:
    """Warn when the thumbnails don't span the movie's actual runtime.

    A BIF's playback timeline is positional: thumbnail *i* is presented at
    ``i * frame_interval``. So ``image_count * interval`` must track the
    source duration, or the scrubber drifts — the failure is silent, and
    surfaces only as previews that lag the playhead.

    This is a backstop, not the fix: the known cause (frames left behind by a
    previous run) is prevented by cleaning the output folder up front. It
    stays because every other route to a wrong count — a partial BIF unpack, a
    truncated extraction — would otherwise ship a wrong-length BIF with
    nothing in the logs to show for it.

    Too few thumbnails from a file whose video stops where the thumbnails do,
    30 s or more before its stated runtime (``is_cut_short``), is the file's fault, not ours: the file
    was cut short, and the warning says so and suggests re-downloading it.
    Every other mismatch is unexplained and asks to be reported.

    Logs only (and tells ``cut_short_callback`` where the video ends, for a cut-short file); a slightly-off count
    is never worth failing an otherwise good preview over.
    """
    duration_s = video_duration_seconds(media_info)
    if duration_s is None:
        return

    interval = config.thumbnail_interval
    expected = duration_s / interval
    # Two intervals of slack absorbs the usual rounding (fps=…:round=up emits
    # a final frame at the tail) without hiding a real mismatch.
    if expected > 0 and abs(image_count - expected) > 2:
        span_s = image_count * interval
        slack_s = 2 * interval
        video_end_s = (
            _probe_video_end_seconds(video_file, duration_s, ffmpeg_path=config.ffmpeg_path)
            if image_count < expected
            else None
        )
        if video_end_s is not None and is_cut_short(video_end_s, duration_s) and span_s >= video_end_s - slack_s:
            logger.warning(
                "'{}' looks cut short: it says it runs {:.0f} min, but its video stops at {:.0f} min, so its "
                "preview thumbnails stop there too. The download or copy was probably interrupted. "
                "Re-download the file and its previews will be rebuilt.",
                os.path.basename(video_file),
                duration_s / 60,
                video_end_s / 60,
            )
            if cut_short_callback is not None:
                cut_short_callback(video_end_s)
            return
        logger.warning(
            "Preview thumbnails for '{}' span {:.0f} min but the video runs {:.0f} min "
            "({} thumbnails x {}s). Scrubbing would be out of sync. "
            "Please report it with this log line. Frames folder: {}",
            os.path.basename(video_file),
            image_count * interval / 60,
            duration_s / 60,
            image_count,
            interval,
            output_folder,
        )


def _keyframe_probe_window_length(gap_limit: float, anchored: bool = False) -> float:
    """Window length, in seconds, for one sample of the keyframe probe.

    Sized so a file whose keyframes honour ``gap_limit`` always lands at
    least two keyframes inside a window — that's what lets the parser read
    "this window held one keyframe" as "the gap here is larger than the
    window", rather than as a measurement artefact.  It is always longer than
    ``gap_limit``, which also keeps the sparse verdict reachable (the probe
    can never report a gap larger than one window).

    Args:
        gap_limit: Largest keyframe gap the caller would still accept.
        anchored: The container's windows open on a keyframe (see
            :data:`KEYFRAME_PROBE_ANCHORED_FORMATS`), so one gap_limit plus a
            margin is enough.  Otherwise the window must fit two full gaps.

    Returns:
        The window length in seconds.
    """
    if anchored:
        return gap_limit * KEYFRAME_PROBE_ANCHORED_WINDOW_FACTOR
    return max(KEYFRAME_PROBE_WINDOW_MIN_S, gap_limit * KEYFRAME_PROBE_WINDOW_FACTOR)


def container_format(media_info) -> str | None:
    """MediaInfo's General ``Format`` for the file (``Matroska``, ``MP4``,
    ``MPEG-TS``...), or ``None`` when MediaInfo didn't report one."""
    tracks = getattr(media_info, "general_tracks", None) or []
    fmt = getattr(tracks[0], "format", None) if tracks else None
    return fmt if isinstance(fmt, str) else None


def _keyframe_probe_min_spacing(window_len: float, gap_limit: float, anchored: bool) -> float:
    """Shortest distance between window starts that keeps adjacent windows
    apart, in seconds.

    Args:
        window_len: The window length from :func:`_keyframe_probe_window_length`.
        gap_limit: Largest keyframe gap the caller would still accept.
        anchored: Whether the container's windows open on a keyframe.

    Returns:
        The minimum spacing; a file whose windows would sit closer is scanned
        in full instead.
    """
    if not anchored:
        return window_len * KEYFRAME_PROBE_MIN_SPACING_FACTOR
    # The 3x term is the algebra above.  -read_intervals rounds each start and
    # each length to whole seconds, which at a 1 s interval eats
    # more than that margin, so the rounded term covers both roundings and the
    # one-gap_limit rewind.
    rounded = round(window_len) + window_len + gap_limit + 1.0
    return max(window_len * KEYFRAME_PROBE_ANCHORED_MIN_SPACING_FACTOR, rounded)


def _keyframe_probe_window_starts(duration_s: float, count: int) -> list[float]:
    """Evenly spaced window start offsets across ``duration_s``.

    Starts sit at ``duration * i / (count + 1)``, so the first window never
    begins at 0 and the last starts one spacing before EOF.  The caller only
    samples a file whose spacing is longer than a window
    (:func:`_keyframe_probe_min_spacing`), so the last window ends inside the
    runtime too: one that ran past the end would answer with the file's final
    keyframe rather than nothing, which reads as a false "sparse here" signal.
    """
    return [duration_s * i / (count + 1) for i in range(1, count + 1)]


def _parse_keyframe_times(stdout: str, dts_fallback: bool) -> list[float]:
    """Extract keyframe timestamps from ``ffprobe`` csv output.

    Input rows are ``pts_time,dts_time,flags`` (``-of csv=p=0``); FFprobe
    prints the fields in that order whatever order they were requested in.
    Fields are read by position because a row can carry more after the
    flags: MPEG-TS rows end in a trailing comma (``10.041700,10.008333,K__,``).
    With ``dts_fallback``, a keyframe whose ``pts_time`` is ``N/A`` uses its
    ``dts_time``: AVI keyframes of MPEG-4 Part 2 (Xvid, DivX) carry only DTS,
    and there DTS equals the display time. Any other codec reorders frames, so
    its DTS runs ahead of the display time; such a keyframe is skipped, which
    leaves the probe without a verdict. Rows whose flags lack ``K`` are
    non-key packets; rows with no usable timestamp are skipped.
    """
    kf_times: list[float] = []
    for line in stdout.splitlines():
        parts = line.strip().split(",")
        if len(parts) < 3:
            continue
        pts, dts, flags = parts[0], parts[1], parts[2]
        # FFprobe flags column contains "K" (or "K_", "K__") on keyframe
        # packets and "_" on non-key. Pure "K" substring check is fine.
        if "K" not in flags:
            continue
        for value in (pts, dts) if dts_fallback else (pts,):
            try:
                kf_times.append(float(value))
                break
            except ValueError:
                continue
    return kf_times


def _max_gap_within_windows(kf_times: list[float], window_len: float) -> float | None:
    """Largest keyframe gap in ``kf_times``, ignoring the jumps *between*
    sample windows.

    The probe issues one ffprobe call covering several disjoint windows, so
    consecutive timestamps in the output straddle a window boundary whenever
    they're further apart than a window is long.  Those jumps are an artefact
    of sampling, not keyframe spacing, and must not be measured.

    A window holding fewer than two keyframes means the real gap there is at
    least ``window_len`` (see :func:`_keyframe_probe_window_length`), which is
    always beyond the caller's limit.  The returned value is then a *lower
    bound* rather than the true gap: the fast/slow decision is still correct,
    but the gap quoted in the caller's log line understates reality on that rare
    path (keyframes further apart than a whole window, which is 1.5 or 3 times
    the gap limit by container).

    Timestamps are de-duplicated first.  ``-read_intervals`` seeks to the
    keyframe *preceding* each window start, so when several windows land in
    the same GOP, ffprobe re-emits that one keyframe once per window.  Left
    in, those repeats cluster together (distance 0) and mask the sparse rule:
    a file with 300 s keyframes reported a 0.0 s gap and was cleared for the
    fast path — the one direction that costs a wasted pass rather than time.

    Returns:
        Max gap in seconds, or ``None`` when no window yielded a measurable
        pair and none looked sparse either (i.e. the probe learned nothing).
    """
    if not kf_times:
        return None

    # Round before de-duplicating: the repeats are re-reads of one packet, so
    # they're byte-identical in the output, but rounding costs nothing and
    # guards against a container reporting the same frame at 1 µs of drift.
    ordered = sorted({round(ts, 3) for ts in kf_times})
    clusters: list[list[float]] = [[ordered[0]]]
    for ts in ordered[1:]:
        if ts - clusters[-1][-1] > window_len:
            clusters.append([ts])
        else:
            clusters[-1].append(ts)

    # Any window holding a lone keyframe dominates the answer: clusters split
    # on jumps larger than a window, so every *measured* gap is <= window_len
    # by construction, and the unmeasurable one is larger than all of them.
    if any(len(cluster) < 2 for cluster in clusters):
        return window_len

    gaps = [b - a for cluster in clusters for a, b in zip(cluster, cluster[1:], strict=False)]
    return max(gaps) if gaps else None


def probe_max_keyframe_gap(
    video_file: str,
    duration_s: float | None = None,
    gap_limit: float | None = None,
    container: str | None = None,
    dts_keyframes: bool = False,
    *,
    ffmpeg_path: str | None = None,
) -> float | None:
    """Return the biggest gap, in seconds, between consecutive keyframes
    on the first video stream — without decoding anything.

    Used by :func:`generate_images` to decide whether
    ``-skip_frame:v nokey`` is safe at the user's configured thumbnail
    interval.  When the largest keyframe gap exceeds the interval, the
    fast keyframe-only decode path produces duplicate thumbnails — the
    fps filter has no fresh input frames to choose from between
    keyframes, so it repeats the previous one across multiple output
    slots (issue #238).

    With ``duration_s`` and ``gap_limit`` known, the file is *sampled*:
    ffprobe seeks to :data:`KEYFRAME_PROBE_WINDOWS` windows spread across
    the runtime and reads only those (discussion #283 — the full-file scan
    this replaced read every byte of the container).  Without them — no
    duration from MediaInfo, or a file too short to sample meaningfully —
    it falls back to scanning the whole file, which is cheap on exactly
    those files.

    Args:
        video_file: Path to the media file.
        duration_s: Runtime in seconds, when known.
        gap_limit: Largest keyframe gap the caller would still accept, used
            to size the sample windows.
        container: MediaInfo's General ``Format``.  A container in
            :data:`KEYFRAME_PROBE_ANCHORED_FORMATS` gets the shorter window.
        dts_keyframes: Read a keyframe's DTS when it has no PTS. Only for
            MPEG-4 Part 2 in AVI, whose DTS is its display time.
        ffmpeg_path: The configured FFmpeg, whose ffprobe is used.

    Returns:
        Max keyframe gap in seconds, or ``None`` when the probe could
        not reach a verdict (corrupt headers, ffprobe failure, fewer
        than two keyframes found).  Callers must treat ``None`` as
        "not safe" — better to take the slow path on a quirky file
        than ship a BIF full of duplicate frames.
    """
    window_len: float | None = None
    read_intervals: str | None = None

    if duration_s and gap_limit and duration_s > 0 and gap_limit > 0:
        anchored = container in KEYFRAME_PROBE_ANCHORED_FORMATS
        candidate = _keyframe_probe_window_length(gap_limit, anchored=anchored)
        min_spacing = _keyframe_probe_min_spacing(candidate, gap_limit, anchored)
        # Sampling needs the runtime to be long enough that the windows sit
        # well apart (see _keyframe_probe_min_spacing). Otherwise adjacent
        # windows merge and their boundary reads as a keyframe gap.
        # Short files fall back to the full scan, which is cheap on exactly
        # those files and exact besides.
        if duration_s > (KEYFRAME_PROBE_WINDOWS + 1) * min_spacing:
            window_len = candidate
            starts = _keyframe_probe_window_starts(duration_s, KEYFRAME_PROBE_WINDOWS)
            read_intervals = ",".join(f"{start:.0f}%+{window_len:.0f}" for start in starts)

    args = ["-select_streams", "V:0"]
    if read_intervals:
        args += ["-read_intervals", read_intervals]
    args += ["-show_entries", "packet=pts_time,dts_time,flags", "-of", "csv=p=0"]
    stdout = media_details.ffprobe_output(
        args,
        video_file,
        ffmpeg_path=ffmpeg_path,
        timeout_s=KEYFRAME_PROBE_TIMEOUT_S,
        what_for="keyframe-probe (sampled)" if read_intervals else "keyframe-probe (full scan)",
    )
    if stdout is None:
        return None

    kf_times = _parse_keyframe_times(stdout, dts_fallback=dts_keyframes)

    if window_len is not None:
        # A file holding less video than its container declares (truncated
        # download, bad remux — MediaInfo still reports the header's runtime)
        # lands its last windows past the real content, where ffprobe answers
        # with the file's final keyframe. That reads as sparse spacing, so such
        # a file takes the slow path. Left deliberately alone, without re-measuring
        # the real runtime: nothing distinguishes it from a healthy file whose tail
        # simply has sparse keyframes (long static end credits), and a correction
        # would turn those from a correct "slow" into a wrong "fast". A truncated file
        # yields a short BIF whichever path it takes, and
        # warn_if_frame_count_disagrees_with_duration is what surfaces that.
        gap = _max_gap_within_windows(kf_times, window_len)
        if gap is None:
            logger.debug(
                "keyframe-probe: sampled {} window(s) of '{}' but found no measurable keyframe pair",
                KEYFRAME_PROBE_WINDOWS,
                video_file,
            )
        return gap

    if len(kf_times) < 2:
        logger.debug("keyframe-probe: full scan of '{}' found {} keyframe(s)", video_file, len(kf_times))
        return None
    return max(b - a for a, b in zip(kf_times, kf_times[1:], strict=False))


def has_duplicate_thumbnails(output_folder: str, threshold: float = KEYFRAME_DUPLICATE_TOLERANCE) -> bool:
    """Return ``True`` when more than ``threshold`` fraction of the
    ``img-*.jpg`` files in ``output_folder`` are byte-identical to the
    immediately preceding image in lexicographic (== timestamp) order.

    This is the post-extract safety net for the keyframe-probe upfront
    check (issue #238).  When the probe wrongly cleared the fast path
    — typically because the file has mid-file GOP variations the probe
    couldn't see — the resulting frame-pack contains runs of identical
    JPEGs.  A high adjacent-duplicate ratio is the unambiguous signature
    of that bug (legitimate consecutive-identical frames from fade-outs
    or solid colour cuts stay well under the tolerance).  ``threshold``
    defaults to :data:`KEYFRAME_DUPLICATE_TOLERANCE` so this safety net and
    the up-front keyframe probe agree on what counts as "too many".

    Hashing ~7000 JPGs of a 4-hour movie takes ~150 ms on warm cache,
    so this runs unconditionally on every successful fast-path output.
    """
    paths = sorted(glob.glob(os.path.join(glob.escape(output_folder), "img-*.jpg")))
    if len(paths) < 2:
        return False
    dup_pairs = 0
    prev_hash: bytes | None = None
    for p in paths:
        try:
            with open(p, "rb") as f:
                # MD5 used here as a fast byte-identity hash, not for any
                # security property — adjacent JPGs that match byte-for-byte
                # are the bug signature (see issue #238). ``usedforsecurity=
                # False`` tells FIPS / bandit this is non-cryptographic.
                h = hashlib.md5(f.read(), usedforsecurity=False).digest()
        except OSError:
            prev_hash = None
            continue
        if prev_hash is not None and h == prev_hash:
            dup_pairs += 1
        prev_hash = h
    return dup_pairs > len(paths) * threshold
