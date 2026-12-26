"""The detectors that read the file itself, whose stored answers carry a version (``markers.versions``)."""

from __future__ import annotations

from media_preview_generator.markers import versions
from media_preview_generator.markers.audio.season_files import (
    SEASON_AUDIO_ANSWER_VERSION,
    SEASON_AUDIO_VERSION,
    season_answer_version,
)
from media_preview_generator.markers.credits.detector_due import CREDITS_TEXT_VERSION
from media_preview_generator.markers.models import MarkerType, Source

T = MarkerType


class TestTheDetectors:
    def test_the_first_end_picture_check_adds_nothing_to_the_season_audio_version(self):
        # Answers stored before the check was counted carry the season version alone and stay current.
        assert season_answer_version(SEASON_AUDIO_VERSION, 1) == SEASON_AUDIO_VERSION

    def test_every_detector_that_reads_the_file_is_listed_at_its_version_now(self):
        found = {a.key: (a.sources, a.types, a.version, a.version_step) for a in versions.answer_versions()}
        assert found == {
            "credits_text": (frozenset({Source.CREDITS_TEXT}), frozenset({T.CREDITS}), CREDITS_TEXT_VERSION, 1_000),
            "season_audio": (
                frozenset({Source.SEASON_AUDIO, Source.SEASON_AUDIO_PREVIOUS}),
                frozenset({T.INTRO}),
                SEASON_AUDIO_ANSWER_VERSION,
                0,
            ),
        }
