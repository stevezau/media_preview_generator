"""Whether the results card counts an audio feature as turned on, asked of the real settings readers."""

from __future__ import annotations

import pytest

from media_preview_generator.results_versions import report


@pytest.mark.parametrize("key", ["loudness", "voice"])
@pytest.mark.parametrize(
    ("server_enabled", "feature_on", "expected"),
    [(True, True, True), (True, False, False), (False, True, False)],
    ids=["on", "feature-off", "server-disabled"],
)
def test_audio_feature_counts_only_on_an_enabled_server(monkeypatch, key, server_enabled, feature_on, expected):
    entry = {"id": "p1", "type": "plex", "name": "Plex", "enabled": server_enabled, "url": "http://x"}
    entry[key] = {"enabled": feature_on, "library_ids": None}
    monkeypatch.setattr(report, "_server_entries", lambda: [entry])

    assert report._is_enabled(key) is expected
