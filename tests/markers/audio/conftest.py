"""Season audio tests share the process-wide count of stuck ffmpegs and ffprobes: none may leak from one test into the
next, where it would quietly stop fingerprints or probes starting."""

import functools

import pytest

from media_preview_generator.markers.audio import fingerprint
from media_preview_generator.media import ffprobe
from tests.markers.audio.season_helpers import episode_files


@pytest.fixture(autouse=True)
def _no_stuck_processes():
    assert fingerprint.stalled_ffmpegs() == 0 and ffprobe.stuck_processes(ffprobe.FFPROBE_REAPER) == 0
    yield
    assert fingerprint.stalled_ffmpegs() == 0 and ffprobe.stuck_processes(ffprobe.FFPROBE_REAPER) == 0


@pytest.fixture
def episodes(tmp_path):
    """``episodes("S01E01", ...)``: those episode files of one show on disk, their paths."""
    return functools.partial(episode_files, tmp_path, "Show (2011)")
