"""MediaInfo's fields for Dolby Vision, HDR and SDR files, and the route each takes."""

from __future__ import annotations

from typing import NamedTuple

import pytest

DV5 = "dv5"

HDR = "hdr"

SDR = "sdr"


class Row(NamedTuple):
    hdr_format: str | None
    hdr_format_profile: str | None
    hdr_format_compatibility: str | None
    transfer_characteristics: str | None
    route: str


REAL_ROWS = [
    # Profile 8.1 (dv_bl_signal_compatibility_id=1) without the ST 2086 SEI: The Lion King (2019) DSNP WEB-DL.
    # One of the 12 library files that used to take the Profile 5 path.
    pytest.param(Row("Dolby Vision", "dvhe.08", None, "PQ", HDR), id="p8_no_st2086"),
    pytest.param(Row("Dolby Vision / SMPTE ST 2086", "dvhe.08 / ", "HDR10 / HDR10", "PQ", HDR), id="p8_st2086"),
    # HDR10+ with no ST 2086 compat entry: Tomorrowland (2015).
    pytest.param(Row("Dolby Vision / SMPTE ST 2094 App 4", "dvhe.08 / ", None, "PQ", HDR), id="p8_hdr10plus"),
    # Profile 8.4 (HLG base, phone recordings).  No library file has it; the fields are MediaInfo's shape for
    # dv_bl_signal_compatibility_id=4.
    pytest.param(Row("Dolby Vision", "dvhe.08", "HLG", "HLG", HDR), id="p84_hlg"),
    # Profile 7 (BL+EL+RPU): Hamnet (2025) Blu-ray.
    pytest.param(Row("Dolby Vision / SMPTE ST 2086", "dvhe.07 / ", "Blu-ray / HDR10", "PQ", HDR), id="p7"),
    # AV1 Profile 10 with an HDR10 base: The Truman Show (1998).
    pytest.param(
        Row("Dolby Vision / SMPTE ST 2086 / SMPTE ST 2086", "dav1.10", "HDR10 / HDR10 / HDR10", "PQ", HDR),
        id="av1_p10",
    ),
    # Mislabelled Profile 5: Falling for Christmas (2022) WEB-DL.  The base layer is plain HDR10 (VUI PQ, limited
    # range) and the HDR10 chain gives the right colours; the Profile 5 reshaping turns reds yellow.
    pytest.param(Row("Dolby Vision / SMPTE ST 2086", "dvhe.05 / ", " / HDR10", "PQ", HDR), id="p5_hdr10_base"),
    # True Profile 5 (IPTPQc2, VUI unspecified, full range): Subservience (2024) Blu-ray.
    pytest.param(Row("Dolby Vision", "dvhe.05", None, None, DV5), id="p5_true"),
    # True Profile 5 listed twice by MediaInfo: One Last Adventure (2026) WEB-DL.
    pytest.param(Row("Dolby Vision / Dolby Vision", "dvhe.05 / dvhe.05", None, None, DV5), id="p5_true_twice"),
    # The #491 reporter's SDR x265 re-encodes keep the source's Dolby Vision record but carry no RPU and declare
    # BT.709.  Reproduced from a real Profile 8 file by stripping the RPU and tagging BT.709.
    pytest.param(Row("Dolby Vision", "dvhe.08", None, "BT.709", SDR), id="dv_record_on_sdr_reencode"),
    # Synthetic: the Dolby Vision tag says Profile 5 although the video declares BT.709.  The two signals disagree,
    # so the file keeps the Profile 5 path.
    pytest.param(Row("Dolby Vision", "dvhe.05", None, "BT.709", DV5), id="p5_tag_declaring_bt709"),
    # Non-DV HDR10, synthetic (MediaInfo's shape for a mastering-display HDR10 stream).
    pytest.param(Row("SMPTE ST 2086", None, "HDR10", "PQ", HDR), id="hdr10"),
    # SDR: Spring Forward (2000) DVD.
    pytest.param(Row(None, None, None, "BT.709", SDR), id="sdr"),
]
