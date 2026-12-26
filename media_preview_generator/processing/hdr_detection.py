"""Pure helpers for detecting Dolby Vision / HDR content and the FFmpeg
stderr signatures that mean our tonemap filter fell over.

Side-effect-free functions of their inputs (media-metadata fields or
a list of stderr lines). Grouping them here keeps the detection
vocabulary in one place so :func:`generate_images` stays focused on
pipeline orchestration.
"""

from __future__ import annotations

import re
from typing import Literal

# MediaInfo's names for the two HDR transfer curves: PQ (SMPTE ST 2084)
# and HLG (ARIB STD-B67).  The standards' own names are accepted too in
# case a MediaInfo build reports those instead of the short names.
_HDR_TRANSFERS = frozenset({"pq", "smpte st 2084", "hlg", "arib std-b67"})


def is_hdr_transfer(transfer_characteristics: str | None) -> bool:
    """Detect an HDR transfer curve (PQ or HLG).

    MediaInfo only fills ``HDR_Format`` when the file carries HDR
    metadata (mastering display, HDR10+, Dolby Vision).  A PQ or HLG
    stream without that metadata is still HDR and still needs tone
    mapping, so the transfer curve is the fallback signal.  Primaries
    alone are not: BT.2020 primaries with a BT.709 / BT.2020 transfer
    are SDR.

    Args:
        transfer_characteristics: Value of
            ``MediaInfo.video_tracks[0].transfer_characteristics``.

    Returns:
        bool: ``True`` for PQ or HLG, ``False`` otherwise.
    """
    if not transfer_characteristics:
        return False
    return transfer_characteristics.strip().lower() in _HDR_TRANSFERS


def is_dolby_vision(hdr_format: str | None) -> bool:
    """Detect any Dolby Vision content (any profile).

    Used to identify DV content so the caller can choose the correct
    tone-mapping strategy:

    * DV Profile 5 (no backward-compat HDR10 layer) — needs a tone mapper that reads the RPU (libplacebo, or
      the OpenCL, CUDA or VideoToolbox filter).
    * DV Profile 7/8 (with HDR10 fallback) — the standard zscale/tonemap
      chain reads the HDR10 base layer and works correctly.

    Args:
        hdr_format: Value of ``MediaInfo.video_tracks[0].hdr_format``.

    Returns:
        bool: ``True`` if Dolby Vision metadata is present, ``False`` otherwise.
    """
    if not hdr_format or hdr_format == "None":
        return False

    return "dolby vision" in hdr_format.lower()


# MediaInfo's names for the transfer curves of an SDR picture.
_SDR_TRANSFERS = frozenset({"bt.709", "bt.601", "bt.470 system m", "bt.470 system b/g", "smpte 240m", "srgb/sycc"})
# Dolby Vision profile tags (MediaInfo's HDR_Format_Profile, e.g. "dvhe.05 / ") whose base layer isn't viewable:
# Profile 5, and AV1 10 (10.0 can't be told from 10.2).
_PROFILE_5_TAG = re.compile(r"^(?:dvhe|dvh1|dvav|dva1)\.05(?:\.\d+)?$")
_AV1_10_TAG = re.compile(r"^dav1\.10(?:\.\d+)?$")

DynamicRange = Literal["sdr", "hdr", "dv_profile5"]


def _profile_tags(hdr_format_profile: object) -> list[str]:
    """The profile tags in MediaInfo's ``HDR_Format_Profile``; anything but a string holds none."""
    if not isinstance(hdr_format_profile, str):
        return []
    return [tag for tag in (part.strip().lower() for part in hdr_format_profile.split("/")) if tag]


def is_profile_5(hdr_format_profile: object) -> bool:
    """Whether the file's Dolby Vision record says Profile 5."""
    return any(_PROFILE_5_TAG.match(tag) for tag in _profile_tags(hdr_format_profile))


def _profile_allows_sdr(hdr_format_profile: object) -> bool:
    """Whether the profile tag is present and none of its tags is Profile 5 or AV1 10."""
    tags = _profile_tags(hdr_format_profile)
    return bool(tags) and not is_profile_5(hdr_format_profile) and not any(_AV1_10_TAG.match(tag) for tag in tags)


def dynamic_range(
    hdr_format: str | None, hdr_format_profile: object, transfer_characteristics: str | None
) -> DynamicRange:
    """Classify a video; every routing decision uses this one answer.

    * ``"hdr"``: a PQ or HLG transfer, or any non-Dolby-Vision HDR format (``SMPTE ST 2086``, HDR10+).
    * ``"sdr"``: no HDR format, or Dolby Vision whose video declares an SDR curve (BT.709...) and whose profile
      tag is present and isn't Profile 5 or AV1 10.  Some re-encodes of Dolby Vision sources keep the record but
      carry no RPU; their picture is SDR and a non-Dolby-Vision player ignores the record.
    * ``"dv_profile5"``: every other Dolby Vision file.  A Profile 5 base layer is IPTPQc2, so its stream declares
      no curve, and only a filter that applies the Dolby Vision reshaping (libplacebo, tonemap_opencl,
      tonemap_cuda or tonemap_videotoolbox) gives correct colours.

    Dolby Vision needs both signals to count as SDR: the record's profile says whether a viewable base layer
    exists, and the declared curve says what that layer is.  When they disagree the file keeps the Profile 5
    path, which is slower but never wrong-coloured.  A library survey of 4,344 Dolby Vision files found every true
    Profile 5 declares no curve and none declares BT.709; Profile 5 files that declare PQ take the HDR path
    correctly.  An ``SMPTE ST 2086`` entry in ``hdr_format`` only means HDR10 static metadata, so it doesn't decide.

    Args:
        hdr_format: Value of ``MediaInfo.video_tracks[0].hdr_format``.
        hdr_format_profile: Value of ``MediaInfo.video_tracks[0].hdr_format_profile``; anything but a string counts
            as absent.
        transfer_characteristics: Value of
            ``MediaInfo.video_tracks[0].transfer_characteristics``.

    Returns:
        ``"hdr"``, ``"dv_profile5"`` or ``"sdr"``.
    """
    if is_hdr_transfer(transfer_characteristics):
        return "hdr"
    if is_dolby_vision(hdr_format):
        declared_sdr = (transfer_characteristics or "").strip().lower() in _SDR_TRANSFERS
        return "sdr" if declared_sdr and _profile_allows_sdr(hdr_format_profile) else "dv_profile5"
    if hdr_format and hdr_format != "None":
        return "hdr"
    return "sdr"


def track_dynamic_range(track: object) -> DynamicRange:
    """:func:`dynamic_range` of a MediaInfo video track (``read_media_info``), reading its fields in one place.

    A Profile 5 video that declares its real matrix, IPTPQc2, declares PQ beside it and is still a true one.
    """
    profile = getattr(track, "hdr_format_profile", None)
    if is_profile_5(profile) and getattr(track, "matrix_coefficients", None) == "IPT-PQ-C2":
        return "dv_profile5"
    return dynamic_range(getattr(track, "hdr_format", None), profile, getattr(track, "transfer_characteristics", None))


def detect_dolby_vision_rpu_error(stderr_lines: list[str]) -> bool:
    """Detect FFmpeg Dolby Vision RPU parsing failures that can abort processing.

    This is intentionally narrow to avoid false positives. It matches a small
    allow-list of known fatal signatures from upstream FFmpeg/libdovi output.

    Args:
        stderr_lines: List of FFmpeg stderr lines

    Returns:
        bool: True if the Dolby Vision RPU error is detected
    """
    if not stderr_lines:
        return False

    # Known fatal Dolby Vision parsing signatures (extend as new cases are reported).
    # Keep these specific to avoid triggering on benign informational/warning messages.
    fatal_signatures = [
        # Some FFmpeg builds append more context after this core message.
        "multiple dolby vision rpus found in one au",
    ]

    stderr_text = " ".join(stderr_lines).lower()
    return any(sig in stderr_text for sig in fatal_signatures)


_ZSCALE_FAILURE_RE = re.compile(
    r"no path between colorspaces"
    r"|zscale: generic error in an external library"
    r"|parsed_zscale_\d+.*generic error in an external library"
    r"|zscale\s*@\s*0x[0-9a-f]+\].*generic error in an external library"
    # zscale says why on its own line ("code 1027: image dimensions must be divisible by subsampling factor"), and
    # the generic error follows on another filter's line.
    r"|\[parsed_zscale_\d+ @ [^\]]*\] code \d+:"
)


def detect_zscale_colorspace_error(stderr_lines: list[str]) -> bool:
    """Detect zscale filter failures caused by unsupported colorspace conversions.

    Dolby Vision Profile 5 (and some other HDR flavours) use IPT-PQ or
    proprietary transfer characteristics that zscale cannot map to linear.
    FFmpeg emits ``code 3074: no path between colorspaces`` and then crashes
    the filter graph, typically producing exit code 187.

    Args:
        stderr_lines: List of FFmpeg stderr lines

    Returns:
        bool: True if a zscale colorspace error is detected
    """
    if not stderr_lines:
        return False

    # Line by line: at DEBUG, FFmpeg names Parsed_zscale_N on every working HDR10 run, and "Generic error in an
    # external library" is also how a CUDA failure ends.
    return any(_ZSCALE_FAILURE_RE.search(line.lower()) for line in stderr_lines)
