"""A schedule tick's loudness and voice activity jobs: one behaviour, two kinds, each with its own words."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from loguru import logger

from media_preview_generator.web import scheduler
from media_preview_generator.web.jobs import JobStatus

KINDS = [
    pytest.param(
        (
            "loudness",
            "media_preview_generator.loudness.job.create_loudness_job",
            "_start_scheduled_loudness_job",
            "Plex loudness",
            "loudness",
        ),
        id="loudness",
    ),
    pytest.param(
        (
            "voice",
            "media_preview_generator.voice.job.create_voice_job",
            "_start_scheduled_voice_job",
            "Plex voice activity",
            "voice activity",
        ),
        id="voice",
    ),
]


@pytest.fixture
def tick(monkeypatch, request):
    kind, create_path, starter, title, noun = request.param
    create = MagicMock(return_value=MagicMock(id="j-1"))
    monkeypatch.setattr(create_path, create)
    state = {"jobs": [], "pin": "plex-1"}
    pin_calls: list = []

    def fake_pin(schedule_id, label, library_ids, server_id):
        pin_calls.append(label)
        if server_id or not library_ids:
            return server_id
        return state["pin"]

    manager = SimpleNamespace(get_all_jobs=lambda: state["jobs"])
    monkeypatch.setattr("media_preview_generator.web.jobs.get_job_manager", lambda: manager)
    monkeypatch.setattr(scheduler, "_pin_server_for_libraries", fake_pin)
    messages: list[str] = []
    sink = logger.add(lambda message: messages.append(str(message).strip()), level="INFO", format="{message}")
    yield SimpleNamespace(
        kind=kind,
        run=getattr(scheduler, starter),
        create=create,
        state=state,
        title=title,
        noun=noun,
        pin_calls=pin_calls,
        messages=messages,
    )
    logger.remove(sink)


pytestmark = pytest.mark.parametrize("tick", KINDS, indirect=True)


def test_a_tick_creates_the_job_with_its_title_source_and_schedule(tick):
    assert tick.run("s1", ["7"], "Films", None, None, {"added_filter": "last_days"}, sort_by="newest") is True

    tick.create.assert_called_once_with(
        library_name=f"{tick.title}: Films",
        priority=3,
        source="schedule",
        libraries=[{"server_id": "plex-1", "library_id": "7"}],
        server_id="plex-1",
        parent_schedule_id="s1",
        scan_filters={"added_filter": "last_days"},
        sort_by="newest",
    )
    assert tick.pin_calls == [tick.kind]


def test_a_tick_without_a_name_says_all_libraries_and_takes_a_given_priority(tick):
    assert tick.run("s1", [], "", 1, None) is True

    kwargs = tick.create.call_args.kwargs
    assert kwargs["library_name"] == f"{tick.title}: all libraries"
    assert kwargs["priority"] == 1
    assert kwargs["libraries"] == [] and kwargs["server_id"] is None


def _running(job_id, kind):
    return SimpleNamespace(id=job_id, parent_schedule_id="s1", kind=kind, config={}, status=JobStatus.RUNNING)


def test_an_unfinished_job_of_the_schedule_blocks_the_next_and_says_so(tick):
    other = "voice" if tick.kind == "loudness" else "loudness"
    tick.state["jobs"] = [_running("ffffff0000000000", other), _running("abcdef0123456789", tick.kind)]

    assert tick.run("s1", [], "All", None, None) is False

    tick.create.assert_not_called()
    assert tick.messages == [
        f"Schedule s1: {tick.noun} job abcdef01 from an earlier run hasn't finished; not starting another"
    ]


def test_an_unfinished_job_of_the_other_kind_doesnt_hold_the_tick_back(tick):
    other = "voice" if tick.kind == "loudness" else "loudness"
    tick.state["jobs"] = [_running("ffffff0000000000", other)]

    assert tick.run("s1", [], "All", None, None) is True

    tick.create.assert_called_once()


def test_exact_picks_go_to_the_job_unpinned(tick):
    pairs = [{"server_id": "plex-1", "library_id": "1"}, {"server_id": "plex-2", "library_id": "2"}]

    assert tick.run("s1", ["1", "2"], "Picks", None, None, pairs=pairs) is True

    kwargs = tick.create.call_args.kwargs
    assert kwargs["libraries"] == pairs and kwargs["server_id"] is None
    assert kwargs["library_name"] == f"{tick.title}: Picks"
    assert tick.pin_calls == []


def test_libraries_no_server_owns_start_nothing(tick):
    tick.state["pin"] = None

    assert tick.run("s1", ["9"], "Films", None, None) is False

    tick.create.assert_not_called()


def test_a_failing_create_is_logged_with_the_kinds_words_and_returns_false(tick):
    tick.create.side_effect = RuntimeError("jobs.db locked")
    errors: list[str] = []
    sink = logger.add(lambda message: errors.append(str(message).strip()), level="ERROR", format="{message}")
    try:
        assert tick.run("s1", [], "All", None, None) is False
    finally:
        logger.remove(sink)

    assert len(errors) == 1
    assert errors[0].startswith(
        f"Scheduled {tick.noun} job s1 could not start. It will try again on its next scheduled tick."
    )


def test_a_load_that_raises_is_logged_with_the_kinds_words(tick, monkeypatch):
    """The kind's module failing to import still names the feature as the old per-kind functions did."""
    import builtins

    real_import = builtins.__import__
    module = "loudness" if tick.kind == "loudness" else "voice"

    def failing_import(name, globals=None, locals=None, fromlist=(), level=0):
        if level == 2 and name == f"{module}.job":
            raise ImportError("boom")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", failing_import)
    errors: list[str] = []
    sink = logger.add(lambda message: errors.append(str(message).strip()), level="ERROR", format="{message}")
    try:
        assert tick.run("s1", [], "All", None, None) is False
    finally:
        logger.remove(sink)

    assert len(errors) == 1
    assert errors[0].startswith(
        f"Scheduled {tick.noun} job s1 could not start. It will try again on its next scheduled tick."
    )
