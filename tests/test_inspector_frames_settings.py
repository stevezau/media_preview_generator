"""What the Inspector's frames route passes on from the settings and from the frame reader's own defaults."""

from __future__ import annotations

import pytest

from media_preview_generator.inspector import frames
from media_preview_generator.web.routes import api_inspector
from media_preview_generator.web.settings_manager import get_settings_manager

SHARED_FLASK_APP = "signed_in"


@pytest.fixture
def ask_for_frames(client, auth_headers, monkeypatch):
    """Call the route for a film the app knows; the answer, and what the frame reader was asked."""
    asked: list[dict] = []
    monkeypatch.setattr(frames, "exact_frames", lambda path, **kwargs: asked.append(kwargs) or [])
    monkeypatch.setattr(api_inspector, "_library_file", lambda path, registry: path)
    monkeypatch.setattr(api_inspector, "_knows", lambda path, registry: True)

    def ask() -> tuple[dict, dict]:
        resp = client.get("/api/inspector/frames", query_string={"path": "/media/Film.mkv"}, headers=auth_headers)
        assert resp.status_code == 200
        return resp.get_json(), asked[-1]

    return ask


@pytest.mark.parametrize(
    ("stored", "sent"),
    [("mobius", "mobius"), (" REINHARD ", "reinhard"), ("sepia", "hable"), ("hable,drop", "hable"), ("", "hable")],
)
def test_the_saved_tone_mapping_is_used_only_when_ffmpeg_knows_it(ask_for_frames, stored, sent):
    get_settings_manager().set("tonemap_algorithm", stored)

    assert ask_for_frames()[1]["tonemap"] == sent


def test_width_and_step_are_the_frame_readers_own(ask_for_frames):
    answer, asked = ask_for_frames()

    assert asked["width"] == frames.DEFAULT_WIDTH
    assert answer["step_ms"] == frames.STEP_MS
