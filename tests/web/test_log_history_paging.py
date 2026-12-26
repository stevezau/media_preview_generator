"""Paging through app.log with /api/logs/history reaches every matching entry."""

from __future__ import annotations

import json

import pytest

from media_preview_generator.web.routes import api_system

SHARED_FLASK_APP = True


def _entry(index: int, level: str = "INFO", ts: str = "") -> str:
    ts = ts or f"2026-03-22 09:{index // 60000:02d}:{index // 1000 % 60:02d}.{index % 1000:03d}"
    return json.dumps({"ts": ts, "level": level, "msg": f"line{index}"})


@pytest.fixture
def history(client, auth_headers, tmp_path, monkeypatch):
    log = tmp_path / "app.log"
    monkeypatch.setattr(api_system, "get_app_log_path", lambda: str(log))

    def read(lines: list[str], **params):
        log.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
        response = client.get("/api/logs/history", query_string=params, headers=auth_headers)
        assert response.status_code == 200, response.get_data(as_text=True)
        return response.get_json()

    return read


def _walk(read, lines: list[str], limit: int, **params) -> list[str]:
    """Every message, oldest first, gathered the way the Logs page's Load older does."""
    messages: list[str] = []
    before = ""
    for _ in range(len(lines) + 1):
        page = read(lines, limit=limit, before=before, **params)
        messages = [e["msg"] for e in page["lines"]] + messages
        if not page["has_more"]:
            return messages
        before = page["oldest_ts"]
    raise AssertionError("has_more never became false")


@pytest.mark.parametrize("total", [7, 10, 11, 29, 30, 31, 100])
def test_load_older_reaches_the_first_line(history, total):
    lines = [_entry(i) for i in range(total)]

    assert _walk(history, lines, limit=10) == [f"line{i}" for i in range(total)]


def test_entries_sharing_the_page_boundary_timestamp_are_not_lost(history):
    same = "2026-03-22 09:00:00.500"
    lines = [_entry(0)] + [_entry(i, ts=same) for i in range(1, 6)] + [_entry(6, ts="2026-03-22 09:00:01.000")]

    assert _walk(history, lines, limit=3) == [f"line{i}" for i in range(7)]


def test_a_level_filter_finds_matches_older_than_many_other_lines(history):
    lines = [_entry(0, "ERROR")] + [_entry(i) for i in range(1, 400)]

    page = history(lines, limit=10, level="ERROR")

    assert [e["msg"] for e in page["lines"]] == ["line0"]
    assert page["has_more"] is False


def test_has_more_is_false_when_only_lines_that_do_not_match_are_left(history):
    lines = [_entry(0)] + [_entry(i, "ERROR") for i in range(1, 4)]

    assert history(lines, limit=3, level="ERROR")["has_more"] is False


def test_a_cursor_written_with_a_t_excludes_the_same_entries(history):
    lines = [_entry(i) for i in range(5)]

    page = history(lines, before="2026-03-22T09:00:00.002")

    assert [e["msg"] for e in page["lines"]] == ["line0", "line1"]


def test_lines_that_are_not_log_entries_are_skipped(history):
    junk = ["123", "null", "[]", '{"a": 1}', '{"ts": 5, "level": "INFO"}', '{"ts": "x", "level": []}', "Traceback"]
    lines = [*junk, _entry(0), *junk]

    page = history(lines)

    assert [e["msg"] for e in page["lines"]] == ["line0"]


def test_a_line_split_across_read_chunks_is_read_whole(history, monkeypatch):
    monkeypatch.setattr(api_system, "_READ_CHUNK", 7)
    lines = [_entry(i) for i in range(4)]

    assert _walk(history, lines, limit=2) == [f"line{i}" for i in range(4)]
