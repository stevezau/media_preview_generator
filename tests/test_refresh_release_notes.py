"""scripts/refresh_release_notes.py: which GitHub releases the image bundles for the What's New popup, and in what
shape. A wrong but valid bundle gives no warning in CI, so the filter and the fields are pinned here."""

from __future__ import annotations

import json

import pytest

from scripts import refresh_release_notes as refresh

pytestmark = pytest.mark.tooling


def _release(tag: str, **over: object) -> dict:
    return {
        "tag_name": tag,
        "name": f"Release {tag}",
        "published_at": "2026-01-02T03:04:05Z",
        "body": "notes",
        "html_url": f"https://github.com/o/r/releases/tag/{tag}",
        "draft": False,
        "author": {"login": "someone"},
        **over,
    }


def test_app_releases_are_kept_with_or_without_a_v():
    assert [e["version"] for e in refresh.normalize([_release("5.6.1"), _release("v4.0.0")])] == ["5.6.1", "4.0.0"]


@pytest.mark.parametrize(
    "tag", ["plugin-v10.11.1.3", "emby-plugin-v1.0.0", "marker-agent-v1.2.0", "plugin-10.11.0.1", "5.6.1-rc1", ""]
)
def test_other_version_streams_are_left_out(tag):
    assert refresh.normalize([_release(tag)]) == []


def test_drafts_are_left_out():
    assert refresh.normalize([_release("5.6.1", draft=True)]) == []


def test_an_entry_holds_the_fields_the_popup_reads():
    assert refresh.normalize([_release("v5.6.1")]) == [
        {
            "version": "5.6.1",
            "name": "Release v5.6.1",
            "date": "2026-01-02T03:04:05Z",
            "body": "notes",
            "url": "https://github.com/o/r/releases/tag/v5.6.1",
        }
    ]


def test_missing_text_becomes_empty_and_the_name_falls_back_to_the_tag():
    entry = refresh.normalize([_release("5.6.1", name=None, body=None, published_at=None, html_url=None)])[0]

    assert entry == {"version": "5.6.1", "name": "5.6.1", "date": "", "body": "", "url": ""}


def test_main_writes_the_filtered_bundle(tmp_path, monkeypatch):
    out = tmp_path / "release_notes.json"
    monkeypatch.setattr(refresh, "OUT_PATH", out)
    monkeypatch.setattr(refresh, "fetch_releases", lambda: [_release("plugin-v10.11.1.3"), _release("5.6.1")])

    assert refresh.main() == 0
    assert [e["version"] for e in json.loads(out.read_text())] == ["5.6.1"]
