"""The detectors that read the file itself, whose stored answers carry a version (``markers.versions``)."""

from __future__ import annotations

from media_preview_generator.markers import versions
from media_preview_generator.markers.audio.season import SEASON_AUDIO_ANSWER_VERSION
from media_preview_generator.markers.credits.detector import CREDITS_TEXT_VERSION
from media_preview_generator.markers.models import MarkerType, Source

T = MarkerType


class TestTheDetectors:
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
