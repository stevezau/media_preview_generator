"""The loudness ffmpeg's time limit, and when none is started."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from media_preview_generator.audio_jobs import supervise
from media_preview_generator.loudness import analyze


def test_each_run_is_limited_by_the_length_of_the_tracks_it_reads(monkeypatch):
    limits: list[float] = []

    def run_command(args, path, **kwargs):
        limits.append(kwargs["timeout_s"])
        raise analyze.LoudnessCancelled("enough")

    monkeypatch.setattr(analyze, "_run_command", run_command)

    with pytest.raises(analyze.LoudnessCancelled):
        analyze.run("ffmpeg", "/m/a.mkv", 1, duration_ms=3_600_000)
    with pytest.raises(analyze.LoudnessCancelled):
        analyze.run_many("ffmpeg", "/m/a.mkv", [(1, "aac", 3_600_000), (2, "aac", 1_800_000)])

    assert limits == [10_800, 10_800 + 5_400]


@pytest.mark.parametrize(("stuck", "started"), [(1, True), (2, False)])
def test_no_ffmpeg_starts_while_earlier_ones_are_stuck_on_a_stalled_mount(monkeypatch, stuck, started):
    popen = MagicMock(side_effect=OSError("stop here"))
    monkeypatch.setattr(analyze.subprocess, "Popen", popen)
    monkeypatch.setattr(supervise, "stuck_processes", lambda name: stuck if name == analyze.REAPER else 0)

    with pytest.raises(analyze.LoudnessError) as raised:
        analyze.run("ffmpeg", "/m/a.mkv", 1, duration_ms=1000)

    assert popen.called is started
    # A timeout isn't recorded against the file in Library Health.
    assert isinstance(raised.value, analyze.LoudnessTimeout) is not started
    # Its own class, so the job keeps the file for a retry instead of failing it.
    assert isinstance(raised.value, analyze.LoudnessStalled) is not started
