"""A file another job of the same kind is analysing waits without a worker (``audio_handlers``)."""

from __future__ import annotations

import threading
from collections import Counter
from collections.abc import Callable
from pathlib import Path

import pytest

from media_preview_generator.audio_jobs import runner as audio_runner
from media_preview_generator.job_kinds import ItemOutcome, KindHandlers
from media_preview_generator.processing.file_waits import FileMustWait
from media_preview_generator.processing.types import ProcessableItem

UP_TO_DATE = "up_to_date"
WAITING_LINE = (
    "another job is analysing this file. This job checks it again when that one is done; "
    "the worker takes other files meanwhile"
)
SKIP_LINE = "the other job analysed it, so there is nothing left to do"


@pytest.fixture(autouse=True)
def _no_files_finished_yet(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(audio_runner, "_finished", Counter(), raising=False)


def _item(tmp_path: Path) -> ProcessableItem:
    return ProcessableItem(canonical_path=str(tmp_path / "Film (2020).mkv"), server_id="", title="Film")


def _handlers(
    process: Callable[..., ItemOutcome],
    *,
    kind: str = "loudness",
    check: Callable[..., ItemOutcome | None] = lambda item, **kwargs: None,
    active: list | None = None,
    forget_cached_reads: Callable[[], None] = lambda: None,
) -> KindHandlers:
    return audio_runner.audio_handlers(
        None,
        kind=kind,
        up_to_date=UP_TO_DATE,
        check=check,
        process=process,
        forget_cached_reads=forget_cached_reads,
        outcome_keys=("written", UP_TO_DATE),
        check_label="Checking",
        check_worker_label="Audio",
        active_files_callback=None if active is None else lambda path, on: active.append((path, on)),
    )


class _Run:
    """A process stage of one file, blocked in its analysis until released."""

    def __init__(self, item: ProcessableItem, kind: str = "loudness", error: Exception | None = None) -> None:
        self.started, self.release = threading.Event(), threading.Event()
        self.raised: BaseException | None = None
        self.error = error

        def process(item, **kwargs):
            self.started.set()
            assert self.release.wait(10)
            if self.error:
                raise self.error
            return ItemOutcome("written", "")

        handlers = _handlers(process, kind=kind)

        def run():
            try:
                handlers.process_fn(item)
            except BaseException as exc:
                self.raised = exc

        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()
        assert self.started.wait(10)

    def finish(self) -> None:
        self.release.set()
        self.thread.join(10)
        assert not self.thread.is_alive()


def test_a_second_run_of_the_same_file_and_kind_raises_file_must_wait(tmp_path: Path) -> None:
    item = _item(tmp_path)
    processed: list[str] = []
    active: list = []
    second = _handlers(lambda item, **kwargs: processed.append(item.canonical_path), active=active)
    first = _Run(item)
    try:
        with pytest.raises(FileMustWait) as refused:
            second.process_fn(item)
        wait = refused.value
        assert wait.waits_for == "another job"
        assert wait.limit_s == audio_runner.ANALYSING_WAIT_LIMIT_S
        assert wait.resume is None
        assert wait.ready() is False
        assert processed == []
        assert active == []
    finally:
        first.finish()
    assert first.raised is None
    assert wait.ready() is True


def test_the_other_kind_on_the_same_file_is_not_blocked(tmp_path: Path) -> None:
    item = _item(tmp_path)
    voice = _handlers(lambda item, **kwargs: ItemOutcome("written", "voice"), kind="voice")
    first = _Run(item, kind="loudness")
    try:
        assert voice.process_fn(item).message == "voice"
    finally:
        first.finish()


def test_the_lock_is_released_when_the_first_run_raises(tmp_path: Path) -> None:
    item = _item(tmp_path)
    first = _Run(item, error=ValueError("broken"))
    first.finish()
    assert isinstance(first.raised, ValueError)
    assert _handlers(lambda item, **kwargs: ItemOutcome("written", "again")).process_fn(item).message == "again"


def test_the_wait_is_logged_once_and_the_skip_once(tmp_path: Path, loguru_caplog) -> None:
    item = _item(tmp_path)
    checks: list[ItemOutcome | None] = [
        None,
        ItemOutcome("written", ""),
        ItemOutcome(UP_TO_DATE, ""),
        ItemOutcome(UP_TO_DATE, ""),
    ]
    second = _handlers(lambda item, **kwargs: None, check=lambda item, **kwargs: checks.pop(0))

    def lines(text: str) -> list[str]:
        return [r.getMessage() for r in loguru_caplog.records if text in r.getMessage()]

    first = _Run(item)
    try:
        for _ in range(2):
            with pytest.raises(FileMustWait):
                second.process_fn(item)
    finally:
        first.finish()
    assert lines(WAITING_LINE) == [f"Film (2020) · {WAITING_LINE}"]

    second.check_fn(item)  # goes to a worker
    second.check_fn(item)  # another outcome
    assert lines(SKIP_LINE) == []
    second.check_fn(item)
    second.check_fn(item)
    assert lines(SKIP_LINE) == [f"Film (2020) · {SKIP_LINE}"]


def test_a_file_that_never_waited_logs_no_skip(tmp_path: Path, loguru_caplog) -> None:
    handlers = _handlers(lambda item, **kwargs: None, check=lambda item, **kwargs: ItemOutcome(UP_TO_DATE, ""))
    handlers.check_fn(_item(tmp_path))
    assert not [r for r in loguru_caplog.records if SKIP_LINE in r.getMessage()]


def _recording(events: list[str], name: str, kind: str = "loudness") -> KindHandlers:
    """Handlers that note in ``events`` each analysis and each time they drop what they cached."""

    def process(item, **kwargs):
        events.append(f"{name} process")
        return ItemOutcome("written", "")

    return _handlers(
        process,
        kind=kind,
        check=lambda item, **kwargs: events.append(f"{name} check"),
        forget_cached_reads=lambda: events.append(f"{name} forget"),
    )


def test_a_job_whose_own_files_finish_keeps_what_it_cached(tmp_path: Path) -> None:
    events: list[str] = []
    handlers = _recording(events, "a")
    for _ in range(3):
        handlers.check_fn(_item(tmp_path))
        handlers.process_fn(_item(tmp_path))

    assert events == ["a check", "a process"] * 3


def test_a_file_another_job_finished_is_read_fresh_once_by_the_next_check(tmp_path: Path) -> None:
    events: list[str] = []
    mine, other = _recording(events, "mine"), _recording(events, "other")
    other.process_fn(_item(tmp_path))
    events.clear()

    mine.check_fn(_item(tmp_path))
    mine.check_fn(_item(tmp_path))

    assert events == ["mine forget", "mine check", "mine check"]


def test_a_file_another_job_finished_is_read_fresh_before_the_next_analysis(tmp_path: Path) -> None:
    events: list[str] = []
    mine, other = _recording(events, "mine"), _recording(events, "other")
    other.process_fn(_item(tmp_path))
    events.clear()

    mine.process_fn(_item(tmp_path))
    mine.process_fn(_item(tmp_path))

    assert events == ["mine forget", "mine process", "mine process"]


def test_a_file_the_other_kind_finished_changes_nothing(tmp_path: Path) -> None:
    events: list[str] = []
    mine, other = _recording(events, "mine"), _recording(events, "other", kind="voice")
    other.process_fn(_item(tmp_path))
    events.clear()

    mine.check_fn(_item(tmp_path))
    mine.process_fn(_item(tmp_path))

    assert events == ["mine check", "mine process"]
