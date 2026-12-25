"""No voice activity helper starts while earlier ones are stuck on a stalled mount."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from media_preview_generator.audio_jobs import supervise
from media_preview_generator.voice import analyze


@pytest.mark.parametrize(("stuck", "started"), [(1, True), (2, False)])
def test_no_helper_starts_while_earlier_ones_are_stuck(monkeypatch, stuck, started):
    popen = MagicMock(side_effect=OSError("stop here"))
    monkeypatch.setattr(analyze.subprocess, "Popen", popen)
    monkeypatch.setattr(supervise, "stuck_processes", lambda name: stuck if name == analyze.REAPER else 0)

    with pytest.raises(analyze.VoiceError) as raised:
        analyze.run("ffmpeg", "/m/a.mkv", 1, 10)

    assert popen.called is started
    assert isinstance(raised.value, analyze.VoiceTimeout) is not started
    # Its own class, so the job keeps the file for a retry instead of failing it.
    assert isinstance(raised.value, analyze.VoiceStalled) is not started
