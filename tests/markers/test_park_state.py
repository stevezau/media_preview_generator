"""A parked Intro & Credits job comes back with every count and promise it left with."""

from __future__ import annotations

import json

from media_preview_generator.marker_types import MarkerType, Source
from media_preview_generator.markers import pipeline_lookups
from media_preview_generator.markers.outcomes import PLEX_DB_BUSY, VERIFY_LATER, ServerStatus
from media_preview_generator.markers.sources.online import LookupResult, Refusal
from media_preview_generator.media.ffprobe import Chapter
from media_preview_generator.servers.base import ServerType
from tests.markers.fakes import FakeRegistry, ready_publisher
from tests.markers.pipeline_helpers import INTRO_ONLY, _ctx, _probe, _registry, _run

OUTCOME = {"markers_published": 1}


def _job(store):
    """A job's context as the runner builds it: one that queues retries for files a busy database refused."""
    ctx = _ctx(store, FakeRegistry({}))
    ctx.busy_writes_retried = True
    return ctx


def _worked_job(store):
    """A job that has something in every count."""
    ctx = _job(store)
    ctx.decided_by.add({MarkerType.INTRO: "chapters", MarkerType.CREDITS: "credits_text"})
    used_up = LookupResult("unavailable", detail="SkipDB budget_exhausted", reason=Refusal.BUDGET)
    refused_key = LookupResult(
        "unavailable", detail="TheIntroDB rejected the API key (HTTP 401)", reason=Refusal.KEY_REFUSED
    )
    for skipped in ({Source.SKIPDB: used_up}, {Source.THEINTRODB: refused_key}):
        pipeline_lookups.count_skipped(ctx, skipped)
    ctx._note_finished([{"server_id": "p", "server_name": "Plex", "status": ServerStatus.WRITTEN.value}])
    ctx.note_missing()
    assert ctx.promise_busy_retry("/m/busy.mkv")
    assert ctx.busy_hold("/m/busy.mkv", [{"reason_code": PLEX_DB_BUSY}])
    ctx._replaced_at_start["/m/replaced.mkv"] = True
    return ctx


def _parked(ctx) -> dict:
    """What the checkpoint file on disk gives back."""
    return json.loads(json.dumps(ctx.snapshot()))


def test_a_parked_job_keeps_every_count_and_promise(store):
    before, after = _worked_job(store), _job(store)
    after.restore(_parked(before))

    assert after.decided_by.snapshot() == {"intro": {"chapters": 1}, "credits": {"credits_text": 1}}
    assert after.busy_promised() == {"/m/busy.mkv"}
    assert after.busy_holds_taken("/m/busy.mkv") == 1
    assert after._replaced_at_start == {"/m/replaced.mkv": True}
    assert after.summary_lines(OUTCOME) == before.summary_lines(OUTCOME) != _job(store).summary_lines(OUTCOME)
    warnings = pipeline_lookups.budget_exhausted_warnings(after)
    assert warnings == pipeline_lookups.budget_exhausted_warnings(before) and len(warnings) == 2
    assert after.take_missing() == 1


def test_the_restored_job_goes_on_counting(store):
    after = _job(store)
    after.restore(_parked(_worked_job(store)))
    locked = LookupResult(
        "unavailable", detail="TheIntroDB rejected the API key (HTTP 403)", reason=Refusal.ACCOUNT_LOCKED
    )
    pipeline_lookups.count_skipped(after, {Source.THEINTRODB: locked})
    after.decided_by.add({MarkerType.INTRO: "chapters"})
    after.note_missing()

    refusal = next(w for w in pipeline_lookups.budget_exhausted_warnings(after) if "API key (" in w)
    assert refusal.startswith("TheIntroDB rejected the API key (HTTP 401): 2 files were checked without it.")
    assert after.decided_by.snapshot()["intro"] == {"chapters": 2}
    assert after.take_missing() == 2


def test_the_saved_names_stay_readable_by_a_job_parked_before_an_update(store):
    assert set(_worked_job(store).snapshot()) == {
        "decided_by",
        "budget_exhausted",
        "key_refused",
        "sent",
        "missing",
        "busy_promised",
        "busy_holds",
        "replaced_at_start",
    }


def test_a_checkpoint_without_the_counts_restores_to_a_fresh_job(store):
    after = _job(store)
    after.restore({})
    assert after.snapshot() == _job(store).snapshot()


def test_a_resumed_files_first_stage_still_knows_the_file_was_replaced(store, media):
    """The stage before the park stored the new file, so the resumed one can't tell on its own."""
    registry = _registry(media, ServerType.PLEX)
    publishers = {"plex-1": ready_publisher()}
    probe = _probe((Chapter(0, 126_771, "Chapter 1"), Chapter(126_771, 157_068, "Intro"), Chapter(157_068, None, "")))
    _run(_ctx(store, registry, settings_raw=INTRO_ONLY), media, publishers, probe=probe)
    resumed = _ctx(store, registry, settings_raw=INTRO_ONLY)
    resumed.restore({"replaced_at_start": {media: True}})

    out, _ = _run(resumed, media, publishers, probe=probe)

    assert [row.get(VERIFY_LATER) for row in out.publisher_rows] == [True]
