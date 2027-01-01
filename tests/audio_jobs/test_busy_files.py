"""A file another job of the same kind is analysing waits without a worker (``audio_handlers``)."""

from __future__ import annotations

import threading
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from media_preview_generator.audio_jobs import runner as audio_runner
from media_preview_generator.audio_jobs.kind import read_source
from media_preview_generator.audio_jobs.ledger import CompletionLedger
from media_preview_generator.job_kinds import ItemOutcome, KindHandlers
from media_preview_generator.processing.file_waits import LEAVE_AFTER_S, OTHER_JOB_LIMIT_S, FileMustWait
from media_preview_generator.processing.types import ProcessableItem
from tests.helpers.fake_clock import FakeClock, patch_wait_clock

UP_TO_DATE = "up_to_date"
WAITING_LINE = (
    "another job is analysing this file. This job checks it again when that one is done; "
    "the worker takes other files meanwhile"
)
SKIP_LINE = "the other job analysed it, so there is nothing left to do"
LEFT_LINE = (
    "another job is analysing this file and is paused. This job leaves the file to it. "
    "Run this job again later if the file still needs it"
)
LEFT_REASON = "Another job is analysing this file and is paused"


@pytest.fixture(autouse=True)
def _no_files_finished_yet(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(audio_runner, "_finished", Counter())


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    return patch_wait_clock(monkeypatch, audio_runner)


def _item(tmp_path: Path) -> ProcessableItem:
    return ProcessableItem(canonical_path=str(tmp_path / "Film (2020).mkv"), server_id="", title="Film")


def _handlers(
    process: Callable[..., ItemOutcome],
    *,
    kind: str = "loudness",
    check: Callable[..., ItemOutcome | None] = lambda item, **kwargs: None,
    active: list | None = None,
    forget_cached_reads: Callable[[], None] = lambda: None,
    freeze_check: Callable[[], bool] | None = None,
) -> KindHandlers:
    return audio_runner.audio_handlers(
        SimpleNamespace(forget_cached_reads=forget_cached_reads, freeze_check=freeze_check),
        SimpleNamespace(kind=kind, up_to_date=UP_TO_DATE, skipped=f"{kind}_skipped", left_to_job=f"{kind}_left_to_job"),
        check=check,
        process=process,
        outcome_keys=("written", UP_TO_DATE),
        check_label="Checking",
        check_worker_label="Audio",
        active_files_callback=None if active is None else lambda path, on: active.append((path, on)),
    )


class _Run:
    """A process stage of one file, blocked in its analysis until released."""

    def __init__(
        self,
        item: ProcessableItem,
        kind: str = "loudness",
        error: Exception | None = None,
        freeze_check: Callable[[], bool] | None = None,
    ) -> None:
        self.started, self.release = threading.Event(), threading.Event()
        self.raised: BaseException | None = None
        self.error = error

        def process(item, **kwargs):
            self.started.set()
            assert self.release.wait(10)
            if self.error:
                raise self.error
            return ItemOutcome("written", "")

        handlers = _handlers(process, kind=kind, freeze_check=freeze_check)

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
        assert wait.limit_s == OTHER_JOB_LIMIT_S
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


def test_a_job_reads_fresh_at_its_first_look_and_keeps_it_while_only_its_own_files_finish(tmp_path: Path) -> None:
    events: list[str] = []
    handlers = _recording(events, "a")
    for _ in range(3):
        handlers.check_fn(_item(tmp_path))
        handlers.process_fn(_item(tmp_path))

    assert events == ["a forget", *["a check", "a process"] * 3]


def _after_both_looked(events: list[str], other_kind: str = "loudness") -> tuple[KindHandlers, KindHandlers]:
    """This job's handlers and another's, each past its first look, with ``events`` empty."""
    mine, other = _recording(events, "mine"), _recording(events, "other", kind=other_kind)
    for handlers in (mine, other):
        handlers.check_fn(ProcessableItem(canonical_path="/nowhere/first.mkv", server_id="", title="first"))
    events.clear()
    return mine, other


def test_a_file_another_job_finished_is_read_fresh_once_by_the_next_check(tmp_path: Path) -> None:
    events: list[str] = []
    mine, other = _after_both_looked(events)
    other.process_fn(_item(tmp_path))
    events.clear()

    mine.check_fn(_item(tmp_path))
    mine.check_fn(_item(tmp_path))

    assert events == ["mine forget", "mine check", "mine check"]


def test_a_file_another_job_finished_is_read_fresh_before_the_next_analysis(tmp_path: Path) -> None:
    events: list[str] = []
    mine, other = _after_both_looked(events)
    other.process_fn(_item(tmp_path))
    events.clear()

    mine.process_fn(_item(tmp_path))
    mine.process_fn(_item(tmp_path))

    assert events == ["mine forget", "mine process", "mine process"]


def test_a_file_the_other_kind_finished_changes_nothing(tmp_path: Path) -> None:
    events: list[str] = []
    mine, other = _after_both_looked(events, other_kind="voice")
    other.process_fn(_item(tmp_path))
    events.clear()

    mine.check_fn(_item(tmp_path))
    mine.process_fn(_item(tmp_path))

    assert events == ["mine check", "mine process"]


def test_no_thread_analyses_while_another_is_still_dropping_the_cached_reads(tmp_path: Path) -> None:
    dropping, dropped, analysed = threading.Event(), threading.Event(), threading.Event()

    def forget() -> None:
        dropping.set()
        assert dropped.wait(10)

    def process(item, **kwargs):
        analysed.set()
        return ItemOutcome("written", "")

    handlers = _handlers(process, forget_cached_reads=forget)
    other_file = ProcessableItem(canonical_path=str(tmp_path / "Other.mkv"), server_id="", title="Other")
    checking = threading.Thread(target=handlers.check_fn, args=(other_file,), daemon=True)
    analysing = threading.Thread(target=handlers.process_fn, args=(_item(tmp_path),), daemon=True)
    checking.start()
    try:
        assert dropping.wait(10)
        analysing.start()
        assert not analysed.wait(0.3)
    finally:
        dropped.set()
    checking.join(10)
    analysing.join(10)
    assert not checking.is_alive() and not analysing.is_alive()
    assert analysed.is_set()


def test_a_file_another_job_is_analysing_goes_to_a_worker_unchecked(tmp_path: Path) -> None:
    item = _item(tmp_path)
    checked: list[str] = []

    def check(item, **kwargs):
        checked.append(item.canonical_path)
        return ItemOutcome(UP_TO_DATE, "")

    second = _handlers(lambda item, **kwargs: None, check=check)
    first = _Run(item)
    try:
        assert second.check_fn(item) is None
        assert checked == []
    finally:
        first.finish()

    assert second.check_fn(item).outcome_key == UP_TO_DATE
    assert checked == [item.canonical_path]


def test_a_resume_leaves_a_saved_file_another_job_is_analysing_to_the_job(tmp_path: Path, monkeypatch) -> None:
    item = _item(tmp_path)
    Path(item.canonical_path).write_bytes(b"film")

    def on_plex(status: str) -> ItemOutcome:
        row = {"server_id": "plex", "server_name": "Plex", "server_type": "plex", "status": status}
        return ItemOutcome(status, "", [row])

    ledger = CompletionLedger(tmp_path, "resume", success=frozenset({"written", UP_TO_DATE}), up_to_date=UP_TO_DATE)
    ledger.record(item, on_plex("written"), read_source(item.canonical_path))
    checked: list[str] = []

    def check_item(item, **kwargs):
        checked.append(item.canonical_path)
        return on_plex(UP_TO_DATE)

    spec = SimpleNamespace(kind="loudness", noun="loudness", check_item=check_item)
    monkeypatch.setattr(audio_runner, "runtime_capacity", lambda kind: {"open": 1})

    def resume() -> tuple[list[ProcessableItem], dict]:
        return audio_runner._restore_progress(
            MagicMock(),
            "resume",
            ledger,
            [item],
            ctx=None,
            spec=spec,
            slot={"held": False},
            cancel_check=lambda: False,
            held_by_pause=lambda: False,
        )

    first = _Run(item)
    try:
        remaining, state = resume()
        assert checked == []
        assert remaining == [item]
        assert state["successful"] == 0
    finally:
        first.finish()

    remaining, state = resume()
    ledger.close()
    assert checked == [item.canonical_path]
    assert remaining == []
    assert state["successful"] == 1


@pytest.mark.parametrize("kind", ["loudness", "voice"])
def test_a_file_a_paused_job_holds_is_left_to_it_by_both_stages_and_logged_once(
    tmp_path: Path, loguru_caplog, kind: str
) -> None:
    item = _item(tmp_path)
    ran: list[str] = []
    second = _handlers(
        lambda item, **kwargs: ran.append("process"),
        kind=kind,
        check=lambda item, **kwargs: ran.append("check"),
    )
    first = _Run(item, kind=kind, freeze_check=lambda: True)
    try:
        outcomes = [second.check_fn(item), second.process_fn(item)]
    finally:
        first.finish()

    assert [(o.outcome_key, o.message, o.publisher_rows) for o in outcomes] == [
        (f"{kind}_left_to_job", LEFT_REASON, [])
    ] * 2
    assert ran == []
    lines = [r.getMessage() for r in loguru_caplog.records if "this file" in r.getMessage()]
    assert lines == [f"Film (2020) · {LEFT_LINE}"]


def test_a_wait_is_over_once_the_holding_job_has_stayed_paused(tmp_path: Path, clock: FakeClock) -> None:
    item = _item(tmp_path)
    paused = [False]
    second = _handlers(lambda item, **kwargs: None)
    first = _Run(item, freeze_check=lambda: paused[0])
    try:
        with pytest.raises(FileMustWait) as refused:
            second.process_fn(item)
        assert refused.value.ready() is False
        paused[0] = True
        assert refused.value.ready() is False
        clock.advance(LEAVE_AFTER_S)
        assert refused.value.ready() is True
    finally:
        first.finish()


@pytest.mark.parametrize("holder_lets_go_first", [False, True], ids=["this-job-resumes", "both-resume"])
@pytest.mark.parametrize("kind", ["loudness", "voice"])
def test_nothing_is_given_up_while_this_job_is_paused_too(
    tmp_path: Path, clock: FakeClock, kind: str, holder_lets_go_first: bool
) -> None:
    # Pause all and Pause schedule stop every job, and they resume together.
    item = _item(tmp_path)
    holder_paused, own_paused = [True], [True]
    checked: list[str] = []
    second = _handlers(
        lambda item, **kwargs: None,
        kind=kind,
        check=lambda item, **kwargs: checked.append("check"),
        freeze_check=lambda: own_paused[0],
    )
    first = _Run(item, kind=kind, freeze_check=lambda: holder_paused[0])
    try:
        assert second.check_fn(item) is None
        with pytest.raises(FileMustWait) as refused:
            second.process_fn(item)
        assert refused.value.ready() is False
        clock.advance(LEAVE_AFTER_S)
        assert refused.value.ready() is False
        assert checked == []
        own_paused[0] = False
        if holder_lets_go_first:
            holder_paused[0] = False
            assert refused.value.ready() is False
            clock.advance(LEAVE_AFTER_S)
            assert refused.value.ready() is False  # the holder runs on
        else:
            assert refused.value.ready() is False
            clock.advance(LEAVE_AFTER_S)
            assert refused.value.ready() is True
            assert second.check_fn(item).outcome_key == f"{kind}_left_to_job"
    finally:
        first.finish()
    if holder_lets_go_first:
        assert refused.value.ready() is True
        second.check_fn(item)
        assert checked == ["check"]
