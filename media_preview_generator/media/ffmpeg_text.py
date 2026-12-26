"""Reading what FFmpeg prints on stderr, for previews, loudness and Intro & Credits.

Outside ``processing/`` so that importing it loads nothing but the standard library: ``loudness.analyze`` is also read
by the Plex database node.
"""

from __future__ import annotations

import re

# Lines that never say why ffmpeg failed: showinfo's per-frame lines ("color_space:unknown" reads as an error to an
# error summary), the end-of-run stats ("video:0KiB audio:0KiB ... muxing overhead: unknown", the progress line) and
# the "Conversion failed!" every failed run ends on, which would hide the line before it.
SAYS_NOTHING_RE = re.compile(
    r"\[Parsed_showinfo_\d+ @|^Conversion failed!\s*$|^frame=|muxing overhead|\bvideo:\d+\w*B\s+audio:\d+\w*B"
)


def extract_ffmpeg_error_summary(stderr_lines: list[str]) -> str:
    """Extract a concise, human-readable error summary from FFmpeg stderr.

    Scans the last lines for the most informative error messages (e.g.
    "Error opening input", "Invalid data found", codec errors) and
    returns the single best line suitable for UI display.

    Args:
        stderr_lines: Full FFmpeg stderr output lines.

    Returns:
        Short error string, or empty string if nothing useful was found.
    """
    if not stderr_lines:
        return ""

    error_keywords = (
        "error",
        "invalid",
        "permission denied",
        "no such file",
        "cannot",
        "failed",
        "unknown",
        "unrecognized",
        "not found",
        "codec",
        "corrupt",
    )

    candidates: list[str] = []
    for line in stderr_lines[-10:]:
        stripped = line.strip()
        if not stripped or SAYS_NOTHING_RE.search(stripped):
            continue
        lower = stripped.lower()
        if not any(kw in lower for kw in error_keywords):
            continue
        # Drop FFmpeg internal address prefixes like "[in#0 @ 0x...]"
        # and demuxer tags like "[matroska,webm @ 0x...]"
        clean = re.sub(r"\[.*?@\s*0x[0-9a-fA-F]+\]\s*", "", stripped).strip()
        if not clean:
            continue
        candidates.append(clean)

    if not candidates:
        return ""

    # Prefer the last line that starts with "Error" — FFmpeg puts the
    # most user-readable summary there (e.g. "Error opening input files:
    # Invalid data found when processing input").
    for candidate in reversed(candidates):
        if candidate.lower().startswith("error"):
            return candidate

    return candidates[-1]
