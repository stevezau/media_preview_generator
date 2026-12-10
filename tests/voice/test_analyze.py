"""voice.analyze.run: which helper failures mean ffmpeg has no decoder for the track."""

from __future__ import annotations

import sys

import pytest

from media_preview_generator.voice import analyze


def _helper(monkeypatch, stderr_lines: list[str], code: int) -> None:
    script = (
        "import sys\n" + "".join(f"print({line!r}, file=sys.stderr)\n" for line in stderr_lines) + f"sys.exit({code})"
    )
    monkeypatch.setattr(analyze, "_helper_command", lambda *args: [sys.executable, "-c", script])


@pytest.mark.parametrize(
    "lines",
    [
        ["ffmpeg exited 1: Error binding filtergraph inputs/outputs: Invalid argument"],
        ["Decoding requested, but no decoder found for: av3a", "ffmpeg exited 1: Error opening filters!"],
        ["Stream #0:1: Unknown codec", "Decoder (codec av3a) not found for input stream #0:1"],
    ],
)
def test_no_decoder_wording_raises_voice_no_decoder(monkeypatch, lines):
    _helper(monkeypatch, lines, 2)
    with pytest.raises(analyze.VoiceNoDecoder):
        analyze.run("ffmpeg", "/media/Film.mkv", 1, 10)


@pytest.mark.parametrize(
    "lines", [["ffmpeg exited 1: Invalid data found when processing input"], ["the voice activity model is missing"]]
)
def test_any_other_failure_is_a_plain_voice_error(monkeypatch, lines):
    _helper(monkeypatch, lines, 2)
    with pytest.raises(analyze.VoiceError) as raised:
        analyze.run("ffmpeg", "/media/Film.mkv", 1, 10)
    assert not isinstance(raised.value, analyze.VoiceNoDecoder)
