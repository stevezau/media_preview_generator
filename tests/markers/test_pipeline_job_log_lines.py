"""Lines of a file's job log and what a run keeps once it has its outcome, and when a stored length stays unmeasured."""

from __future__ import annotations

import os
from dataclasses import replace

import pytest
from loguru import logger

from media_preview_generator.markers.outcomes import EXTRAS_NOT_CHECKED, FileOutcome
from media_preview_generator.markers.probe import ProbeError, ProbeStalledError, ProbeTimeoutError
from media_preview_generator.servers.base import ServerType
from tests.markers import pipeline_helpers
from tests.markers.fakes import ready_publisher
from tests.markers.older_build_rows import unstamp
from tests.markers.pipeline_helpers import (
    CHAPTERS_BOTH,
    DUR,
    INTRO_CH,
    _ctx,
    _probe,
    _registry,
    _run,
)
from tests.markers.store_seeds import duration_remeasured

media = pipeline_helpers.media
# Longer than any real video (a subtitle track's garbage length), so it is measured again.
OVERLONG_MS = 4_297_767_936


@pytest.fixture
def job_log():
    """The messages the job log gets (``job_log.write_line``)."""
    lines: list[str] = []
    handler = logger.add(
        lambda message: lines.append(message.record["message"]),
        level="INFO",
        format="{message}",
        filter=lambda record: record["module"] == "job_log",
    )
    yield lines
    logger.remove(handler)


def _jellyfin(store, media, raw=None):
    reg = _registry(media, ServerType.JELLYFIN)
    pub = ready_publisher("jellyfin_bridge")

    def run(*, force=False, **kwargs):
        return _run(_ctx(store, reg, settings_raw=raw, force=force), media, {"jellyfin-1": pub}, **kwargs)

    return run


class TestChaptersLine:
    @pytest.mark.parametrize(("enabled", "lines"), [(True, 1), (False, 0)], ids=["on", "off"])
    def test_a_probed_file_shows_its_chapters_only_with_the_source_on(self, store, media, job_log, enabled, lines):
        raw = {"sources": [{"id": "chapters", "enabled": enabled}, {"id": "theintrodb", "enabled": True}]}
        run = _jellyfin(store, media, raw)
        run(probe=_probe(CHAPTERS_BOTH))
        # A marker of the user's own gives the next run something to send, so the file's lines are written.
        store.save_user_markers(
            store.get_file(media).id, [replace(INTRO_CH, start_ms=5_000)], settings_fingerprint="fp"
        )
        job_log.clear()

        run(probe=_probe(CHAPTERS_BOTH), force=True)

        assert any("Checking TheIntroDB" in line for line in job_log)
        assert len([line for line in job_log if "Checking chapters" in line]) == lines


class TestNothingCheckedLine:
    @pytest.mark.parametrize(
        ("stage", "kwargs", "ending"),
        [
            ("check", {}, ": File not found on disk"),
            ("process", {"worker_name": "GPU Worker 2"}, " (skipped: File not found on disk, 0 s)"),
        ],
        ids=["checking", "worker"],
    )
    def test_a_file_not_on_disk_is_named(self, store, media, job_log, stage, kwargs, ending):
        run = _jellyfin(store, media)
        os.remove(media)

        out, _ = run(stage=stage, **kwargs)

        assert out.outcome_key == FileOutcome.FILE_NOT_FOUND.value
        (line,) = job_log
        assert "Rick and Morty" in line
        if stage == "check":
            assert line.endswith(ending)
        else:
            assert line.startswith("GPU Worker 2 completed: ") and "(skipped: File not found on disk" in line

    def test_a_file_no_server_has_is_named(self, store, media, job_log):
        ctx = _ctx(store, _registry(media))

        out, _ = _run(ctx, media, {})

        assert out.outcome_key == FileOutcome.NO_OWNERS.value
        assert job_log == [f"Rick and Morty (2013) S01E01: {out.message}"]

    def test_an_extra_is_named(self, store, media, job_log):
        extra = os.path.join(os.path.dirname(media), "Behind it-trailer.mkv")

        out, _ = _run(_ctx(store, _registry(media, ServerType.JELLYFIN)), extra, {})

        assert out.outcome_key == FileOutcome.SKIPPED.value
        (line,) = job_log
        assert line.endswith(f": {EXTRAS_NOT_CHECKED}")


def test_a_finished_cut_short_file_leaves_nothing_behind_in_the_job(store, media):
    ctx = _ctx(store, _registry(media, ServerType.JELLYFIN))
    ctx._fitted_logged[media] = set()
    per_file = (
        ctx._refreshed,
        ctx._pending_skips,
        ctx._run_notes,
        ctx._answers_before,
        ctx._replaced_at_start,
        ctx._fitted_logged,
    )

    _run(ctx, media, {"jellyfin-1": ready_publisher("jellyfin_bridge")}, probe=_probe(CHAPTERS_BOTH))

    assert not any(media in kept for kept in per_file)


class TestRemeasure:
    """A stored length over 12 h is measured again; only a probe that looked at it counts."""

    @pytest.mark.parametrize(
        ("failure", "asked_again"),
        [(ProbeStalledError("stuck"), 1), (ProbeTimeoutError("slow"), 1), (ProbeError("bad"), 0)],
        ids=["stalled", "timed-out", "unreadable"],
    )
    def test_the_next_run_asks_again_only_when_ffprobe_never_looked(self, store, media, failure, asked_again):
        run = _jellyfin(store, media)
        run(probe=_probe(duration=OVERLONG_MS))
        file_id = store.get_file(media).id
        unstamp(store, file_id)  # stored by a build from before the stamp
        assert not duration_remeasured(store, file_id)

        run(probe_effect=failure)
        _, probe = run(probe=_probe(duration=DUR))

        assert probe.call_count == asked_again
