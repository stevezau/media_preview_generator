"""What happens to Plex's chapter thumbnails after the previews, and what the result says when they can't be made.

The preview half, the chapter functions and the wait for Plex's Analyze are stand-ins, so each way out is reached.
"""

from __future__ import annotations

from dataclasses import replace
from unittest.mock import patch

import pytest

from media_preview_generator.processing import chapters
from media_preview_generator.processing import multi_server as ms
from media_preview_generator.processing.ffmpeg_exits import CancellationError
from media_preview_generator.processing.multi_server import process_canonical_path
from media_preview_generator.processing.publish_results import (
    MultiServerResult,
    MultiServerStatus,
    PublisherResult,
    PublisherStatus,
)
from media_preview_generator.servers import Library, ServerRegistry, ServerType
from media_preview_generator.servers.plex_chapters import ChapterError
from tests.helpers.multi_server import seed_canonical_file, server_config

READY = chapters.ChapterOutcome("ready", 2, 2, "Chapter thumbnails ready")
INCOMPLETE = "Previews ready; chapter thumbnails incomplete"


class Pass:
    """One file on a Plex server with chapter thumbnails on; ``result`` is what the preview half returned."""

    def __init__(self, tmp_path, config):
        self.config = config
        self.media = seed_canonical_file(tmp_path / "movies", name="Movie.mkv")
        libraries = [Library(id="1", name="Movies", remote_paths=(str(self.media.parent),), enabled=True)]
        output = {"adapter": "plex_bundle", "plex_config_folder": "/cfg", "chapter_thumbnails": True}
        self.registry = ServerRegistry.from_settings(
            [server_config(server_id="plex", server_type=ServerType.PLEX, libraries=libraries, output=output)]
        )
        self.result = self.previews(str(self.media), PublisherStatus.SKIPPED_OUTPUT_EXISTS, MultiServerStatus.SKIPPED)
        self.planned: list[str] = []
        self.prepare_error: BaseException | None = None
        self.refreshed: object = True
        self.published: object = READY
        self.work_needed = True
        self.on_wait = lambda: None
        self.publish_calls = 0

    def previews(self, path, row, status) -> MultiServerResult:
        rows = [PublisherResult(server_id="plex", server_name="Plex", adapter_name="plex_bundle", status=row)]
        return MultiServerResult(canonical_path=path, status=status, publishers=rows, message="previews")

    def _prepare(self, server, server_config, path, config, *, source_fingerprint=None, **kwargs):
        self.planned.append(path)
        if self.prepare_error:
            raise self.prepare_error
        return chapters.ChapterPlan(
            server=server,
            canonical_path=path,
            source_fingerprint=ms.get_source_fingerprint(path),
            folder=self.media.parent / "Chapters",
            profile={},
            outcome=chapters.ChapterOutcome("queued"),
        )

    def _wait(self, *args, **kwargs):
        self.on_wait()
        if isinstance(self.refreshed, BaseException):
            raise self.refreshed
        return self.refreshed

    def _publish(self, plan, config, **kwargs):
        self.publish_calls += 1
        if isinstance(self.published, BaseException):
            raise self.published
        return self.published

    def run(self, **kwargs):
        with (
            patch.object(ms, "process_canonical_path_previews", return_value=self.result),
            patch.object(ms, "wait_for_plex_refresh", self._wait),
            patch.object(chapters, "prepare_chapters", self._prepare),
            patch.object(chapters, "chapter_work_needed", lambda *a, **k: self.work_needed),
            patch.object(chapters, "publish_chapters", self._publish),
        ):
            return process_canonical_path(str(self.media), self.registry, self.config, **kwargs)


@pytest.fixture
def run(tmp_path, mock_config):
    return Pass(tmp_path, mock_config)


def test_ready_chapters_turn_a_skipped_file_into_a_published_one(run):
    phases, progress = [], []

    result = run.run(phase_callback=phases.append, chapter_progress_callback=progress.append)

    row = result.publishers[0]
    assert (result.status, row.status) == (MultiServerStatus.PUBLISHED, PublisherStatus.PUBLISHED)
    assert result.message == "Chapter thumbnails updated; previews already existed"
    assert row.message == "Preview ready; chapter thumbnails ready"
    assert row.artifacts == {
        "bif": {"status": "skipped_output_exists"},
        "chapters": {**READY.to_dict(), "updated": True},
    }
    assert phases == ["Chapter thumbnails for Plex…"]
    assert [p and p["stage"] for p in progress] == ["preparing", None, "preparing", "preparing"]


@pytest.mark.parametrize(
    ("refreshed", "published", "status", "words"),
    [
        (False, READY, PublisherStatus.PUBLISHED_PENDING_CHAPTERS, "chapters waiting: Waiting for Plex to analyse"),
        (OSError("gone"), READY, PublisherStatus.PUBLISHED_CHAPTERS_FAILED, "chapters failed: gone"),
        (True, RuntimeError("decoder"), PublisherStatus.PUBLISHED_CHAPTERS_FAILED, "chapters failed: decoder"),
    ],
)
def test_unfinished_chapters_are_reported_on_plexs_row(run, refreshed, published, status, words):
    run.refreshed, run.published = refreshed, published

    result = run.run()

    assert result.publishers[0].status is status
    assert words in result.publishers[0].message
    assert result.publishers[0].artifacts["chapters"]["updated"] is False
    assert (result.status, result.message) == (MultiServerStatus.SKIPPED, INCOMPLETE)


def test_a_plan_that_fails_is_reported_and_nothing_is_published(run):
    run.prepare_error = ChapterError("no such part", code="source_changed")

    result = run.run()

    assert result.publishers[0].status is PublisherStatus.PUBLISHED_CHAPTERS_FAILED
    assert "no such part" in result.publishers[0].message
    assert run.publish_calls == 0


def test_a_source_replaced_while_waiting_for_analyze_publishes_no_chapters(run):
    run.on_wait = lambda: run.media.write_bytes(b"another release of the film")

    result = run.run()

    assert run.publish_calls == 0
    assert "Source changed while waiting for Plex Analyze" in result.publishers[0].message


def test_an_error_reading_the_item_again_is_reported(run):
    run.on_wait = lambda: setattr(run, "prepare_error", ValueError("unreadable"))

    result = run.run()

    assert run.publish_calls == 0
    assert "chapters failed: unreadable" in result.publishers[0].message


@pytest.mark.parametrize("where", ["prepare_error", "refreshed", "published"])
def test_a_cancel_is_never_turned_into_a_chapter_failure(run, where):
    setattr(run, where, CancellationError("stop"))

    with pytest.raises(CancellationError):
        run.run()


def test_a_cancel_after_the_previews_stops_before_any_chapter_work(run):
    with pytest.raises(CancellationError, match="Chapter processing cancelled"):
        run.run(cancel_check=lambda: True)

    assert run.publish_calls == 0


def test_a_file_found_at_another_path_is_planned_again_there(run):
    moved = seed_canonical_file(run.media.parent / "other", name="Movie.mkv")
    run.result = replace(run.result, canonical_path=str(moved))

    run.run()

    assert run.planned == [str(run.media), str(moved), str(moved)]


def test_a_check_only_run_with_nothing_to_do_reports_the_chapters_ready(run):
    run.work_needed = False

    result = run.run(check_only=True)

    assert result.status is MultiServerStatus.SKIPPED
    assert result.publishers[0].artifacts["chapters"]["updated"] is False
    assert run.publish_calls == 0


def test_a_check_only_run_hands_over_a_file_with_chapter_work(run):
    result = run.run(check_only=True)

    assert result.status is MultiServerStatus.NEEDS_GENERATION
    assert result.message == "Enabled preview outputs need generation or registration"


def test_a_server_whose_preview_failed_gets_no_chapter_thumbnails(run):
    run.result = run.previews(str(run.media), PublisherStatus.FAILED, MultiServerStatus.PUBLISHED)

    result = run.run()

    assert result.publishers[0].artifacts == {}
    assert run.publish_calls == 0
