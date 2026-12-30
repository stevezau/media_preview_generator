"""Keep chapter registration after Plex's destructive Analyze request completes."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from media_preview_generator.processing import chapters, multi_server
from media_preview_generator.processing.ffmpeg_exits import CancellationError
from media_preview_generator.processing.file_waits import FileMustWait
from media_preview_generator.processing.plex_refresh import PlexRefreshQueue
from media_preview_generator.processing.publish_results import (
    MultiServerResult,
    MultiServerStatus,
    PublisherResult,
    PublisherStatus,
)
from tests.conftest import CTIME_ONLY_CHANGES, change_ctime_only
from tests.helpers.chapters import _registry
from tests.helpers.waiting import wait_for


@pytest.mark.parametrize("result", [True, False, "offline"])
def test_barrier_requires_successful_http_completion(result):
    def refresh(path, item_id):
        assert (path, item_id) == ("movie", "42")
        if result == "offline":
            raise ConnectionError("offline")
        return result

    queue = PlexRefreshQueue(idle_seconds=0.01)
    server = SimpleNamespace(id="plex", name="Plex", refresh_preview_metadata=refresh)
    try:
        assert queue.enqueue(server, "movie", "42")
        assert queue.wait("plex", "movie", required=True, timeout=2) is (result is True)
        assert queue.wait("plex", "untouched") is True
        assert queue.wait("plex", "untouched", required=True) is False
    finally:
        queue.close()


def test_barrier_includes_a_newer_pending_generation_and_has_bounded_wait():
    first, release_first, second, release_second = Event(), Event(), Event(), Event()
    calls = []

    def refresh(path, item_id):
        calls.append((path, item_id))
        if len(calls) == 1:
            first.set()
            assert release_first.wait(2)
        else:
            second.set()
            assert release_second.wait(2)
        return True

    queue = PlexRefreshQueue(idle_seconds=0.01)
    server = SimpleNamespace(id="plex", name="Plex", refresh_preview_metadata=refresh)
    try:
        assert queue.enqueue(server, "movie", "1")
        assert first.wait(2)
        assert queue.enqueue(server, "movie", "2")
        release_first.set()
        assert second.wait(2)
        assert not queue.wait("plex", "movie", required=True, timeout=0.01)
        with pytest.raises(CancellationError, match="waiting for Plex Analyze"):
            queue.wait("plex", "movie", cancel_check=lambda: True)
        release_second.set()
        assert queue.wait("plex", "movie", required=True, timeout=2)
        assert calls == [("movie", "1"), ("movie", "2")]
    finally:
        release_first.set()
        release_second.set()
        queue.close()


def test_queue_worker_cannot_wait_for_itself():
    queue = PlexRefreshQueue(idle_seconds=0.01)
    observations = []

    def refresh(path, item_id):
        observations.append(queue.wait("plex", path, required=True, timeout=2))
        return True

    server = SimpleNamespace(id="plex", name="Plex", refresh_preview_metadata=refresh)
    try:
        queue.enqueue(server, "movie", "1")
        assert queue.wait("plex", "movie", required=True, timeout=2)
        assert observations == [False]
    finally:
        queue.close()


def _pipeline(plan, monkeypatch, *, required=True, outputs=(), status=PublisherStatus.PUBLISHED):
    registry = _registry(plan)
    plan.server = registry.get("plex")
    publisher = PublisherResult(
        "plex",
        "Plex",
        "plex_bundle",
        status,
        output_paths=list(outputs),
        plex_refresh_requested=required,
    )
    previews = MagicMock(return_value=MultiServerResult(plan.canonical_path, MultiServerStatus.PUBLISHED, [publisher]))
    monkeypatch.setattr(multi_server, "process_canonical_path_previews", previews)
    monkeypatch.setattr(multi_server, "resolve_publishers", lambda *_a, **_kw: [(plan.server, None, "1")])
    return registry, previews, publisher


def test_delayed_analyze_then_fresh_registration_reuses_all_jpegs(
    chapter_plan, chapter_config, chapter_extraction, monkeypatch
):
    extract, register = chapter_extraction
    assert chapters.publish_chapters(chapter_plan, chapter_config).status == "ready"
    extract.reset_mock()
    register.reset_mock()
    registry, previews, publisher = _pipeline(chapter_plan, monkeypatch)
    initial = chapter_plan.target
    current = [initial]
    prepare = MagicMock(side_effect=lambda *_a, **_kw: replace(chapter_plan, target=current[0]))
    monkeypatch.setattr(chapters, "prepare_chapters", prepare)
    started, release, waiting = Event(), Event(), Event()
    queue = PlexRefreshQueue(idle_seconds=0.01)

    def analyze(path, item_id):
        assert (path, item_id) == (chapter_plan.canonical_path, "1")
        started.set()
        assert release.wait(2)
        current[0] = replace(initial, source_updated_at=101)
        return True

    chapter_plan.server.refresh_preview_metadata = analyze

    def preview(*_args, **kwargs):
        assert kwargs["cancel_check"] is cancel_check
        queue.enqueue(chapter_plan.server, chapter_plan.canonical_path, "1")
        return MultiServerResult(chapter_plan.canonical_path, MultiServerStatus.PUBLISHED, [publisher])

    previews.side_effect = preview

    def wait(server_id, path, **kwargs):
        assert (server_id, path) == ("plex", chapter_plan.canonical_path)
        assert kwargs == {"required": True, "timeout": 30.0, "cancel_check": cancel_check}
        waiting.set()
        return queue.wait(server_id, path, **{**kwargs, "timeout": 2})

    monkeypatch.setattr(multi_server, "wait_for_plex_refresh", wait)

    def cancel_check():
        return False

    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(
                multi_server.process_canonical_path,
                chapter_plan.canonical_path,
                registry,
                chapter_config,
                cancel_check=cancel_check,
            )
            assert started.wait(2) and waiting.wait(2)
            register.assert_not_called()
            release.set()
            result = future.result(timeout=2)
        assert result.publishers[0].artifacts["chapters"]["status"] == "ready"
        assert prepare.call_count == 2
        assert prepare.call_args.kwargs == {
            "item_id_hint": 1,
            "cancel_check": cancel_check,
            "trust_server_hash": True,
            "regenerate": False,
        }
        extract.assert_not_called()
        assert register.call_args.args[:2] == (chapter_plan.server, current[0])
        assert set(register.call_args.args[2]) == {1, 2}
        register.call_args.kwargs["verify_source"]()
    finally:
        release.set()
        queue.close()


@pytest.mark.parametrize("condition", ["failed_request", "source_changed"])
def test_unconfirmed_refresh_never_publishes_chapters(
    chapter_plan, chapter_config, chapter_extraction, monkeypatch, condition
):
    bif = chapter_plan.folder.parent / "index-sd.bif"
    bif.write_bytes(b"bif")
    registry, _previews, publisher = _pipeline(chapter_plan, monkeypatch, outputs=[bif])
    monkeypatch.setattr(chapters, "prepare_chapters", lambda *_a, **_kw: chapter_plan)

    def wait(*_args, **_kwargs):
        if condition == "source_changed":
            from pathlib import Path

            Path(chapter_plan.canonical_path).write_bytes(b"replacement")
        return condition != "failed_request"

    monkeypatch.setattr(multi_server, "wait_for_plex_refresh", wait)
    result = multi_server.process_canonical_path(chapter_plan.canonical_path, registry, chapter_config)
    assert result.publishers[0] is publisher
    outcome = publisher.artifacts["chapters"]
    assert outcome["status"] == ("failed" if condition == "source_changed" else "waiting")
    assert outcome["retryable"]
    assert bif.read_bytes() == b"bif"
    chapter_extraction[0].assert_not_called()
    chapter_extraction[1].assert_not_called()


def test_a_catch_up_analyze_for_a_skipped_preview_doesnt_hold_the_worker(
    chapter_plan, chapter_config, chapter_extraction, monkeypatch
):
    """The catch-up Analyze queues behind newly written previews, so the chapters retry on a later run."""
    registry, _previews, publisher = _pipeline(chapter_plan, monkeypatch, status=PublisherStatus.SKIPPED_OUTPUT_EXISTS)
    monkeypatch.setattr(chapters, "prepare_chapters", lambda *_a, **_kw: chapter_plan)
    started, release = Event(), Event()

    def analyze(path, item_id):
        started.set()
        assert release.wait(2)
        return True

    chapter_plan.server.refresh_preview_metadata = analyze
    queue = PlexRefreshQueue(idle_seconds=0.01)
    wait = MagicMock(wraps=queue.wait)
    monkeypatch.setattr(multi_server, "wait_for_plex_refresh", wait)
    try:
        assert queue.enqueue(chapter_plan.server, chapter_plan.canonical_path, "1", quiet=True)
        assert started.wait(2)
        result = multi_server.process_canonical_path(chapter_plan.canonical_path, registry, chapter_config)
    finally:
        release.set()
        queue.close()
    assert wait.call_args.kwargs["timeout"] == 0.0
    assert wait.call_args.kwargs["required"] is True
    outcome = result.publishers[0].artifacts["chapters"]
    assert outcome["status"] == "waiting"
    assert outcome["retryable"]
    chapter_extraction[1].assert_not_called()


@pytest.mark.parametrize("how", CTIME_ONLY_CHANGES)
def test_metadata_only_change_while_waiting_for_analyze_still_publishes_chapters(
    chapter_plan, chapter_config, chapter_extraction, monkeypatch, how
):
    """A hard link, chmod or *arr re-import moves the change time, not the chapter frames' source."""
    registry, _previews, publisher = _pipeline(chapter_plan, monkeypatch)
    monkeypatch.setattr(chapters, "prepare_chapters", lambda *_a, **_kw: chapter_plan)

    def wait(*_args, **_kwargs):
        change_ctime_only(chapter_plan.canonical_path, how)
        return True

    monkeypatch.setattr(multi_server, "wait_for_plex_refresh", wait)
    multi_server.process_canonical_path(chapter_plan.canonical_path, registry, chapter_config)
    assert publisher.artifacts["chapters"]["status"] == "ready"
    assert chapter_extraction[1].call_count == 1


@pytest.mark.parametrize("requested", [False, True])
def test_check_phase_cannot_accept_ready_images_with_analyze_pending(
    chapter_plan, chapter_config, chapter_extraction, monkeypatch, requested
):
    chapters.publish_chapters(chapter_plan, chapter_config)
    images = chapters._fresh_images(chapter_plan)
    chapter_plan.target = replace(
        chapter_plan.target,
        chapters=tuple(
            replace(
                c, thumb_url=f"/library/media/2/chapterImages/{c.index}?mpgChapter={images[str(c.index)]['sha256']}"
            )
            for c in chapter_plan.target.chapters
        ),
    )
    assert not chapters.chapter_work_needed(chapter_plan)
    registry, _preview, _publisher = _pipeline(chapter_plan, monkeypatch, required=requested)
    monkeypatch.setattr(chapters, "prepare_chapters", lambda *_a, **_kw: chapter_plan)
    wait = MagicMock(return_value=False)
    monkeypatch.setattr(multi_server, "wait_for_plex_refresh", wait)
    result = multi_server.process_canonical_path(chapter_plan.canonical_path, registry, chapter_config, check_only=True)
    assert result.status is MultiServerStatus.NEEDS_GENERATION
    if requested:
        wait.assert_not_called()
    else:
        wait.assert_called_once_with("plex", chapter_plan.canonical_path, timeout=0)


def _plex_queue(plan, monkeypatch, publisher, previews):
    """A real refresh queue whose Analyze of the plan's file runs until ``release`` is set."""
    queue = PlexRefreshQueue(idle_seconds=0.01)
    started, release = Event(), Event()

    def analyze(path, item_id):
        started.set()
        assert release.wait(5)
        return True

    plan.server.refresh_preview_metadata = analyze

    def preview(*_args, **_kwargs):
        assert queue.enqueue(plan.server, plan.canonical_path, "1")
        assert started.wait(2)
        return MultiServerResult(plan.canonical_path, MultiServerStatus.PUBLISHED, [publisher])

    previews.side_effect = preview
    monkeypatch.setattr(multi_server, "wait_for_plex_refresh", MagicMock(wraps=queue.wait))
    monkeypatch.setattr(multi_server, "is_plex_refresh_queued", queue.is_queued)
    monkeypatch.setattr(multi_server, "wait_for_plex_turn", queue.wait_for_turn)
    return queue, release


_CALLBACKS = {"cancel_check": lambda: False, "progress_callback": None}


def test_the_worker_is_free_while_plex_analyses_and_the_rest_finishes_the_same_result(
    chapter_plan, chapter_config, chapter_extraction, monkeypatch
):
    registry, previews, publisher = _pipeline(chapter_plan, monkeypatch)
    monkeypatch.setattr(chapters, "prepare_chapters", lambda *_a, **_kw: chapter_plan)
    queue, release = _plex_queue(chapter_plan, monkeypatch, publisher, previews)
    try:
        with pytest.raises(FileMustWait, match="waiting for Plex") as caught:
            multi_server.process_canonical_path(chapter_plan.canonical_path, registry, chapter_config, may_wait=True)
        wait = caught.value
        assert wait.limit_s == 300
        assert not wait.ready()
        assert wait.result.publishers == [publisher]
        chapter_extraction[0].assert_not_called()

        release.set()
        assert queue.wait("plex", chapter_plan.canonical_path, required=True, timeout=2)
        assert wait.ready()
        with pytest.raises(CancellationError):
            wait.resume(cancel_check=lambda: True, progress_callback=None)
        chapter_extraction[1].assert_not_called()
        progress = MagicMock()
        result = wait.resume(cancel_check=lambda: False, progress_callback=progress)
    finally:
        release.set()
        queue.close()

    assert previews.call_count == 1, "the preview half runs once"
    assert result is wait.result
    assert (result.status, result.message) == (MultiServerStatus.PUBLISHED, "Previews and chapter thumbnails ready")
    assert publisher.artifacts["chapters"]["status"] == "ready"
    chapter_extraction[1].assert_called_once()
    assert progress.called, "the worker that goes on shows the progress"


@pytest.mark.parametrize(("ahead", "expected"), [(10, "freed at once"), (9, "freed once Plex took one more")])
def test_the_worker_waits_here_while_plex_has_many_files_to_analyse_first(ahead, expected):
    """Previews made faster than Plex analyses them would otherwise pile up until none gets its chapters in time."""
    queue = PlexRefreshQueue(idle_seconds=0.01)
    turns = [Event() for _ in range(11)]
    server = SimpleNamespace(id="plex", name="Plex")
    server.refresh_preview_metadata = lambda path, _item_id: turns[int(path)].wait(5)
    try:
        for number in range(11):  # one being analysed, nine waiting, then the file asked about
            assert queue.enqueue(server, str(number), str(number))
            if number == 0:
                wait_for(lambda: not queue._pending)
        with ThreadPoolExecutor(1) as pool:
            waited = pool.submit(queue.wait_for_turn, "plex", "10", ahead=ahead, timeout=60)
            if ahead == 9:
                with pytest.raises(TimeoutError):
                    waited.result(timeout=0.5)
                turns[0].set()
            waited.result(timeout=10)
        assert queue.is_queued("plex", "10"), expected
        queue.wait_for_turn("plex", "10", ahead=0, timeout=0.05)
        assert queue.is_queued("plex", "10"), "freed at the limit, with files still ahead"
        with pytest.raises(CancellationError):
            queue.wait_for_turn("plex", "10", ahead=0, timeout=5, cancel_check=lambda: True)
    finally:
        for turn in turns:
            turn.set()
        queue.close()


def test_a_file_far_back_in_plexs_line_keeps_its_worker_first(
    chapter_plan, chapter_config, chapter_extraction, monkeypatch
):
    registry, previews, publisher = _pipeline(chapter_plan, monkeypatch)
    monkeypatch.setattr(chapters, "prepare_chapters", lambda *_a, **_kw: chapter_plan)
    queue, release = _plex_queue(chapter_plan, monkeypatch, publisher, previews)
    turn = MagicMock()
    monkeypatch.setattr(multi_server, "wait_for_plex_turn", turn)
    try:
        with pytest.raises(FileMustWait):
            multi_server.process_canonical_path(chapter_plan.canonical_path, registry, chapter_config, may_wait=True)
    finally:
        release.set()
        queue.close()

    turn.assert_called_once()
    assert turn.call_args.args == ("plex", chapter_plan.canonical_path)
    assert turn.call_args.kwargs["ahead"] == 10
    assert 25 < turn.call_args.kwargs["timeout"] <= 30


def test_a_preview_that_was_already_there_is_not_kept_aside_for_plex(
    chapter_plan, chapter_config, chapter_extraction, monkeypatch
):
    """Its Analyze is a catch-up behind the new previews', so the chapters are left to a retry."""
    registry, previews, publisher = _pipeline(chapter_plan, monkeypatch, status=PublisherStatus.SKIPPED_OUTPUT_EXISTS)
    monkeypatch.setattr(chapters, "prepare_chapters", lambda *_a, **_kw: chapter_plan)
    queue, release = _plex_queue(chapter_plan, monkeypatch, publisher, previews)
    try:
        multi_server.process_canonical_path(chapter_plan.canonical_path, registry, chapter_config, may_wait=True)
    finally:
        release.set()
        queue.close()

    assert publisher.artifacts["chapters"]["status"] == "waiting"
    chapter_extraction[1].assert_not_called()


def test_a_file_plex_never_got_to_ends_with_its_chapters_still_to_make(
    chapter_plan, chapter_config, chapter_extraction, monkeypatch
):
    """Once the limit is up the job must end; a retry adds the chapter thumbnails."""
    registry, previews, publisher = _pipeline(chapter_plan, monkeypatch)
    monkeypatch.setattr(chapters, "prepare_chapters", lambda *_a, **_kw: chapter_plan)
    queue, release = _plex_queue(chapter_plan, monkeypatch, publisher, previews)
    try:
        with pytest.raises(FileMustWait) as caught:
            multi_server.process_canonical_path(chapter_plan.canonical_path, registry, chapter_config, may_wait=True)
        result = caught.value.resume(**_CALLBACKS)
    finally:
        release.set()
        queue.close()

    assert multi_server.wait_for_plex_refresh.call_args.kwargs["timeout"] == 0.0
    assert publisher.status is PublisherStatus.PUBLISHED_PENDING_CHAPTERS
    assert result.message == "Previews ready; chapter thumbnails incomplete"
    chapter_extraction[1].assert_not_called()


@pytest.mark.parametrize("may_wait", [False, True])
def test_a_video_without_chapters_never_waits_for_plex(
    chapter_plan, chapter_config, chapter_extraction, monkeypatch, may_wait
):
    registry, previews, publisher = _pipeline(chapter_plan, monkeypatch)
    none = replace(
        chapter_plan,
        target=replace(chapter_plan.target, chapters=()),
        outcome=chapters.ChapterOutcome("none", message="No chapters"),
    )
    prepare = MagicMock(return_value=none)
    monkeypatch.setattr(chapters, "prepare_chapters", prepare)
    queue, release = _plex_queue(chapter_plan, monkeypatch, publisher, previews)
    try:
        result = multi_server.process_canonical_path(
            chapter_plan.canonical_path, registry, chapter_config, may_wait=may_wait
        )
    finally:
        release.set()
        queue.close()

    multi_server.wait_for_plex_refresh.assert_not_called()
    assert prepare.call_count == 1
    assert publisher.status is PublisherStatus.PUBLISHED
    assert publisher.artifacts["chapters"]["status"] == "none"
    assert result.status is MultiServerStatus.PUBLISHED


def test_a_video_replaced_meanwhile_is_not_taken_for_one_without_chapters(
    chapter_plan, chapter_config, chapter_extraction, monkeypatch
):
    registry, previews, publisher = _pipeline(chapter_plan, monkeypatch)
    none = replace(chapter_plan, outcome=chapters.ChapterOutcome("none", message="No chapters"))
    monkeypatch.setattr(chapters, "prepare_chapters", lambda *_a, **_kw: none)
    monkeypatch.setattr(multi_server, "wait_for_plex_refresh", lambda *_a, **_kw: True)

    def preview(*_args, **_kwargs):
        Path(chapter_plan.canonical_path).write_bytes(b"another video, with chapters")
        return MultiServerResult(chapter_plan.canonical_path, MultiServerStatus.PUBLISHED, [publisher])

    previews.side_effect = preview
    multi_server.process_canonical_path(chapter_plan.canonical_path, registry, chapter_config)

    assert publisher.artifacts["chapters"]["status"] == "failed"
    assert publisher.artifacts["chapters"]["retryable"]
