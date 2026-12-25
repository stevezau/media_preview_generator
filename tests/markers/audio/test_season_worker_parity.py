"""``season_audio_needs_worker`` and the detector take the same steps: what the check says needs no worker decodes
nothing when the detector then runs where the check did."""

from __future__ import annotations

import pytest

from media_preview_generator.markers.audio import season
from media_preview_generator.markers.models import Candidate, MarkerType, Source
from media_preview_generator.servers.base import ServerType
from tests.markers.audio.helpers import Audio, season_spec
from tests.markers.audio.season_helpers import (  # noqa: F401 - fixtures
    _episode_points,
    _fingerprint_seasons,
    _publish,
    show,
)
from tests.markers.pipeline_helpers import _ctx, _registry


@pytest.mark.parametrize("listed_elsewhere", [False, True], ids=["nothing-listed", "listed-elsewhere"])
def test_an_opening_the_other_seasons_completed_takes_a_worker_only_to_read_frames(
    store,
    show,  # noqa: F811
    listed_elsewhere,
):
    s1, s2, s3 = show(1), show(2), show(3)
    with Audio(points=_episode_points) as audio:
        _fingerprint_seasons(store, s1, s2)
        assert _publish(store, s3[0])[0] == (0, 31)
        rec = store.get_file(s3[0])
        if listed_elsewhere:
            listed = [Candidate(MarkerType.INTRO, 200_000, 240_000, Source.THEINTRODB)]
            store.replace_evidence(rec.id, Source.THEINTRODB, listed)
        settings = {
            "sources": [{"id": "theintrodb", "enabled": True}],
            "detect": {"intro": True, "credits": False},
        }
        ctx = _ctx(store, _registry(s3[0], ServerType.PLEX), detectors=(season_spec(),), settings_raw=settings)

        needs = season.season_audio_needs_worker(rec, ctx)
        audio.read.clear()
        audio.decoded.clear()
        season.detect_season_audio(rec, ctx=ctx)

    assert needs is listed_elsewhere
    assert bool(audio.read or audio.decoded) is listed_elsewhere
