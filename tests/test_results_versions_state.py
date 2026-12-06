"""Tests for the results versions registry and settings state."""

import importlib.util
from datetime import UTC, datetime
from pathlib import Path

import pytest

from media_preview_generator.results_versions import registry, state
from media_preview_generator.web import settings_manager as sm_module

NOW = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)


@pytest.fixture
def settings(tmp_path):
    sm_module.reset_settings_manager()
    manager = sm_module.get_settings_manager(str(tmp_path))
    yield manager
    sm_module.reset_settings_manager()


def _entry(seen, offer=None, redone=None):
    return {"seen": list(seen), "since": "2026-01-01T00:00:00+00:00", "offer": offer, "redone": redone}


def _all_current(overrides=None):
    entries = {key: _entry(registry.current_version(key)) for key in registry.FEATURES}
    entries.update(overrides or {})
    return entries


def test_sync_creates_missing_entries_without_offer(settings):
    assert state.sync_versions(NOW) == []
    current = state.read_state()
    assert set(current) == set(registry.FEATURES)
    for key, feature_state in current.items():
        assert feature_state.seen == registry.current_version(key)
        assert feature_state.offer is None


def test_bump_sets_pending_and_resets_since_and_redone(settings, monkeypatch):
    settings.set(
        "results_versions",
        _all_current({"previews": _entry((1,), "keep", "2026-01-01T00:00:00+00:00")}),
    )
    monkeypatch.setattr(registry, "PREVIEWS_VERSION", 2)

    assert state.sync_versions(NOW) == ["previews"]

    entry = state.read_state()["previews"]
    assert entry.seen == (2,)
    assert entry.since == NOW.isoformat()
    assert entry.offer == "pending"
    assert entry.redone is None


def test_intro_credits_pair_any_component_bump_is_pending(settings, monkeypatch):
    monkeypatch.setattr(registry, "current_version", lambda key: (14, 6) if key == "intro_credits" else (1,))
    settings.set("results_versions", _all_current({"intro_credits": _entry((14, 5))}))
    assert state.sync_versions(NOW) == ["intro_credits"]

    settings.set("results_versions", _all_current({"intro_credits": _entry((15, 6), "keep")}))
    assert state.sync_versions(NOW) == []
    assert state.read_state()["intro_credits"].seen == (15, 6)
    assert state.read_state()["intro_credits"].offer == "keep"


@pytest.mark.parametrize("garbage", ["x", {"previews": 5}, {"previews": {"seen": "a"}}, {"previews": {"seen": []}}])
def test_garbage_value_is_ignored_not_raised(settings, garbage):
    settings.set("results_versions", garbage)

    assert "previews" not in state.read_state()
    assert state.sync_versions(NOW) == []
    assert state.read_state()["previews"].seen == registry.current_version("previews")


def test_keep_all_pending_only_touches_pending(settings):
    settings.set(
        "results_versions",
        _all_current({"previews": _entry((1,), "pending"), "loudness": _entry((1,), "redo")}),
    )

    assert state.keep_all_pending() == ["previews"]

    current = state.read_state()
    assert current["previews"].offer == "keep"
    assert current["loudness"].offer == "redo"


def test_set_offer_and_mark_redone(settings):
    state.sync_versions(NOW)
    state.set_offer("previews", "redo")
    state.mark_redone("previews", NOW)
    entry = state.read_state()["previews"]
    assert entry.offer == "redo"
    assert entry.redone == NOW.isoformat()
    with pytest.raises(ValueError):
        state.set_offer("previews", "pending")


def test_every_feature_with_a_bumped_version_has_an_improvement_line():
    spec = importlib.util.spec_from_file_location(
        "check_prose", Path(__file__).resolve().parents[1] / "scripts" / "check_prose.py"
    )
    check_prose = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(check_prose)

    for key, feature in registry.FEATURES.items():
        if registry.current_version(key) != feature.baseline:
            assert feature.improvement, key
        for dash in ("—", "–"):
            assert dash not in feature.improvement
        assert not check_prose.DASH.search(feature.improvement)
        assert not check_prose.PADDING.search(feature.improvement)
