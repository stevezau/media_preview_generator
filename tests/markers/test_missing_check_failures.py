"""A fault in a job's check of a missing file shows in the normal log."""

from __future__ import annotations

from types import SimpleNamespace

from loguru import logger

from media_preview_generator.markers import missing


def test_it_is_a_warning_with_its_message(monkeypatch):
    def broken(*_args):
        raise TypeError("roots is not a tuple")

    monkeypatch.setattr(missing, "_missing", broken)
    lines: list[str] = []
    handler = logger.add(lines.append, level="WARNING", format="{message}")
    try:
        marked = missing.mark_if_missing(None, SimpleNamespace(missing_since=None, canonical_path="/m/a.mkv"), [])
    finally:
        logger.remove(handler)

    assert marked is False
    assert [line.strip() for line in lines] == [
        "Couldn't tell whether files are missing from disk: TypeError: roots is not a tuple"
    ]
