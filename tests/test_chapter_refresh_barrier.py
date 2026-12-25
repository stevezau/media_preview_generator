"""Keep chapter registration after Plex's destructive Analyze request completes."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from media_preview_generator.processing import chapters, multi_server
from media_preview_generator.processing.generator import CancellationError
from media_preview_generator.processing.multi_server import (
    MultiServerResult,
    MultiServerStatus,
    PublisherResult,
    PublisherStatus,
)
from media_preview_generator.processing.plex_refresh import PlexRefreshQueue
from tests.conftest import CTIME_ONLY_CHANGES, change_ctime_only
from tests.test_processing_chapters import _registry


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
    monkeypatch.setattr(multi_server, "_process_canonical_path_previews", previews)
    monkeypatch.setattr(multi_server, "_resolve_publishers", lambda *_a, **_kw: [(plan.server, None, "1")])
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
