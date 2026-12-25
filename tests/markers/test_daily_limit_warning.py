"""The job warning for a used-up daily lookup limit: what it tells a user who already saved a TheIntroDB key."""

from __future__ import annotations

import pytest

from media_preview_generator.markers import pipeline
from media_preview_generator.markers.models import Source
from media_preview_generator.markers.sources.online import LookupResult, Refusal
from media_preview_generator.servers.base import ServerType
from tests.markers import pipeline_helpers
from tests.markers.pipeline_helpers import _ctx, _registry

# pipeline_helpers fixtures, shared by name (an import of them reads as unused to the linter).
media = pipeline_helpers.media

KEY_HINT = "add a TheIntroDB API key"


def _warning(store, media, source: Source, settings_raw) -> str:
    ctx = _ctx(store, _registry(media, ServerType.PLEX), settings_raw=settings_raw)
    answer = LookupResult("unavailable", detail=f"{source.value} budget_exhausted", reason=Refusal.BUDGET)
    pipeline._count_skipped(ctx, {source: answer})
    (warning,) = pipeline.budget_exhausted_warnings(ctx)
    return warning


@pytest.mark.parametrize(
    ("api_key", "hinted"), [("", True), ("a-saved-key", False)], ids=["no-key-saved", "a-key-is-saved"]
)
def test_only_a_user_without_a_theintrodb_key_is_told_to_add_one(store, media, api_key, hinted):
    raw = {"sources": [{"id": "theintrodb", "enabled": True, "api_key": api_key}]}
    warning = _warning(store, media, Source.THEINTRODB, raw)
    assert warning.startswith("TheIntroDB's daily lookup limit was reached: 1 file was checked without it.")
    assert (KEY_HINT in warning) is hinted
    assert warning.endswith(")." if hinted else "after it resets.")


def test_a_source_without_keys_never_mentions_one(store, media):
    raw = {"sources": [{"id": "theintrodb", "enabled": True}, {"id": "skipdb", "enabled": True}]}
    assert "API key" not in _warning(store, media, Source.SKIPDB, raw)
