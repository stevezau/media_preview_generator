"""The built-in routing rules in ``jobs.routing.RULES``: "dolby_vision" (needs a GPU) and "hdr" (prefers one)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, call, patch

import pytest
from pymediainfo import MediaInfo

from media_preview_generator.jobs import routing
from media_preview_generator.jobs.dispatcher import JobDispatcher
from media_preview_generator.jobs.job_tracker import JobTracker
from media_preview_generator.jobs.routing import (
    Requirement,
    dolby_vision_reason,
    file_requirement,
    hdr_reason,
    profile5_waits_for_gpu,
)
from media_preview_generator.jobs.worker import Worker, WorkerPool
from media_preview_generator.processing.publish_results import MultiServerResult, MultiServerStatus
from media_preview_generator.processing.types import ProcessableItem
from tests.helpers.dv_rows import DV5, HDR, REAL_ROWS

HDR10_FIXTURE = Path(__file__).parents[1] / "fixtures" / "media" / "hdr10_tiny.mkv"
MEDIAINFO = "media_preview_generator.processing.media_details.MediaInfo"
PROCESS = "media_preview_generator.processing.multi_server.process_canonical_path"
FILM = "/m/Film (2020).mkv"


def _info(hdr_format: str | None, transfer: str | None, profile: str | None = None) -> MagicMock:
    track = MagicMock(hdr_format=hdr_format, hdr_format_profile=profile, transfer_characteristics=transfer)
    return MagicMock(video_tracks=[track])


class TestReasons:
    @pytest.mark.parametrize(
        ("hdr_format", "transfer", "dolby_vision", "hdr"),
        [
            ("Dolby Vision", None, "Dolby Vision Profile 5", None),
            ("Dolby Vision", "BT.709", "Dolby Vision Profile 5", None),  # no profile tag: stays Profile 5
            ("Dolby Vision", "Unspecified", "Dolby Vision Profile 5", None),
            ("Dolby Vision", "PQ", None, "HDR"),  # Profile 8.1
            ("Dolby Vision", "HLG", None, "HDR"),  # Profile 8.4
            ("Dolby Vision / SMPTE ST 2094 App 4", "PQ", None, "HDR"),
            ("SMPTE ST 2094 App 4", "PQ", None, "HDR"),  # HDR10+
            ("SMPTE ST 2086", "PQ", None, "HDR"),  # HDR10
            (None, "PQ", None, "HDR"),
            (None, "SMPTE ST 2084", None, "HDR"),
            (None, "HLG", None, "HDR"),
            (None, "ARIB STD-B67", None, "HDR"),
            ("SMPTE ST 2086", None, None, "HDR"),
            (None, "BT.709", None, None),
            (None, "BT.2020 (10-bit)", None, None),  # BT.2020 without an HDR curve is SDR
            ("None", None, None, None),
            ("", "", None, None),
            (None, None, None, None),
        ],
    )
    def test_each_rule_names_the_files_it_matches(self, hdr_format, transfer, dolby_vision, hdr):
        info = _info(hdr_format, transfer)

        assert (dolby_vision_reason(info), hdr_reason(info)) == (dolby_vision, hdr)

    @pytest.mark.parametrize(
        ("profile", "dolby_vision", "hdr"),
        [
            ("dvhe.08", None, None),  # a Dolby Vision record on an SDR re-encode is plain SDR
            ("dvhe.05", "Dolby Vision Profile 5", None),  # the tag and the curve disagree: Profile 5 path
            (None, "Dolby Vision Profile 5", None),
        ],
    )
    def test_dolby_vision_on_a_bt709_video_is_sdr_only_when_its_profile_isnt_5(self, profile, dolby_vision, hdr):
        info = _info("Dolby Vision", "BT.709", profile)

        assert (dolby_vision_reason(info), hdr_reason(info)) == (dolby_vision, hdr)

    def test_a_file_mediainfo_couldnt_open_or_without_video_matches_no_rule(self):
        for info in (None, MagicMock(video_tracks=[])):
            assert dolby_vision_reason(info) is None
            assert hdr_reason(info) is None

    @pytest.mark.parametrize("row", REAL_ROWS)
    def test_a_real_file_matches_the_rule_for_the_path_its_previews_take(self, row):
        """The rows test_dv_routing_real_fields.py runs through generate_images: routing and processing agree."""
        info = _info(row.hdr_format, row.transfer_characteristics, row.hdr_format_profile)

        assert (dolby_vision_reason(info) is not None) is (row.route == DV5)
        assert (hdr_reason(info) is not None) is (row.route == HDR)


class TestSwitches:
    @pytest.mark.parametrize(
        ("saved", "expected"),
        [
            (None, {"dolby_vision": True, "hdr": False}),
            ({}, {"dolby_vision": True, "hdr": False}),
            ("dolby_vision", {"dolby_vision": True, "hdr": False}),
            ({"dolby_vision": False, "hdr": True}, {"dolby_vision": False, "hdr": True}),
            ({"dolby_vision": "false", "hdr": 1, "gone": True}, {"dolby_vision": True, "hdr": False}),
        ],
        ids=["missing", "empty", "not-an-object", "saved", "hand-edited"],
    )
    def test_a_switch_is_its_saved_true_or_false_else_the_rules_default(self, saved, expected):
        assert routing.rule_states(saved) == expected

    @pytest.mark.parametrize(("saved", "waits"), [({}, True), ({"dolby_vision": False}, False), ({"hdr": True}, True)])
    def test_profile5_waits_for_a_gpu_while_its_rule_is_on(self, saved, waits):
        assert profile5_waits_for_gpu(saved) is waits

    @pytest.mark.skipif(not MediaInfo.can_parse(), reason="libmediainfo isn't installed")
    def test_a_real_hdr10_file_prefers_a_gpu(self):
        config = MagicMock(routing_rules={"hdr": True})

        assert file_requirement(str(HDR10_FIXTURE), config) == Requirement("HDR", needs=False)


class TestCheck:
    """The check labels a file with what its rules want, reading only its headers."""

    @staticmethod
    def _run_check(saved_rules: dict, fields: tuple) -> tuple[JobTracker, ProcessableItem, MagicMock]:
        pool = WorkerPool(selected_gpus=[])
        pool.workers.extend([Worker(0, "GPU", "NVIDIA", "/dev/nvidia0", 0, "Quadro"), Worker(1, "CPU")])
        tracker = JobTracker("j1", [], MagicMock(routing_rules=saved_rules), MagicMock())
        item = ProcessableItem(canonical_path=FILM, server_id="s1", title="Film (2020).mkv")
        result = MultiServerResult(canonical_path=FILM, status=MultiServerStatus.NEEDS_GENERATION)
        with patch(PROCESS, return_value=result), patch(MEDIAINFO) as mediainfo:
            mediainfo.parse.return_value = _info(*fields)
            JobDispatcher(pool)._run_check(tracker, item)
        return tracker, item, mediainfo.parse

    @pytest.mark.parametrize(
        ("saved", "fields", "expected"),
        [
            ({}, ("Dolby Vision", None), Requirement("Dolby Vision Profile 5", needs=True)),
            ({}, ("SMPTE ST 2086", "PQ"), None),
            ({"hdr": True}, ("SMPTE ST 2086", "PQ"), Requirement("HDR", needs=False)),
            (
                {"hdr": True},
                ("Dolby Vision", None),
                Requirement("Dolby Vision Profile 5", needs=True),
            ),
            ({"hdr": True}, (None, "BT.709"), None),
        ],
        ids=["dv5-default", "hdr10-default", "hdr10-hdr-on", "dv5-hdr-on", "sdr"],
    )
    def test_the_check_labels_a_file_by_its_video(self, saved, fields, expected):
        tracker, item, parse = self._run_check(saved, fields)

        assert list(tracker.item_queue) == [item]
        assert tracker.requirements == ({FILM: expected} if expected else {})
        assert tracker.needed == ({FILM: expected} if expected and expected.needs else {})
        assert parse.call_args_list == [call(FILM, parse_speed=0)]

    def test_with_every_rule_off_the_check_reads_nothing(self):
        tracker, item, parse = self._run_check({"dolby_vision": False, "hdr": False}, ("Dolby Vision", None))

        assert (list(tracker.item_queue), tracker.requirements) == ([item], {})
        parse.assert_not_called()
