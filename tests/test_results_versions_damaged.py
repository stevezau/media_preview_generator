"""Results versions read values that something else damaged: a preview's note, or the stored setting."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from media_preview_generator.output.journal import outputs_older
from media_preview_generator.results_versions import registry, state
from media_preview_generator.web import settings_manager as sm_module

NOW = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)


@pytest.fixture
def settings(tmp_path):
    sm_module.reset_settings_manager()
    manager = sm_module.get_settings_manager(str(tmp_path))
    yield manager
    sm_module.reset_settings_manager()


@pytest.mark.parametrize("recorded", ["2", None, 2.5], ids=["text", "null", "fraction"])
def test_a_note_whose_version_is_not_a_whole_number_counts_as_version_1(tmp_path, recorded):
    output = tmp_path / "out.bif"
    output.write_bytes(b"bif")
    (tmp_path / "out.bif.meta").write_text(json.dumps({"schema": 1, "results_version": recorded}))

    assert outputs_older([output], content_addressed=False, since_epoch=None, current_version=2) is True
    assert outputs_older([output], content_addressed=False, since_epoch=None, current_version=1) is False


def test_a_stored_version_of_another_length_is_recorded_again_without_offering_a_redo(settings):
    current = registry.current_version("previews")
    stored = {"seen": [*current, 1], "since": "2026-01-01T00:00:00+00:00", "offer": "keep", "redone": None}
    settings.set(state.SETTINGS_KEY, {"previews": stored})

    assert state.sync_versions(NOW) == []

    entry = state.read_state()["previews"]
    assert (entry.seen, entry.since, entry.offer) == (current, NOW.isoformat(), None)
