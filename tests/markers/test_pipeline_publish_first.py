"""A file other sources decided is published by the check stage before the credits reader reads it (#449)."""

from __future__ import annotations

import pytest

from media_preview_generator.marker_types import Candidate, Marker, MarkerType, Source
from media_preview_generator.markers import pipeline_item
from media_preview_generator.markers.credits import detector, detector_reads, frames
from media_preview_generator.markers.outcomes import FileOutcome
from media_preview_generator.markers.sources.online import LookupResult
from media_preview_generator.plex_db.errors import Capability, CapabilityReport
from media_preview_generator.processing.file_waits import FileMustWait, holding
from media_preview_generator.servers.base import ServerType
from tests.markers.fakes import ready_publisher, ready_publisher_for
from tests.markers.pipeline_helpers import DUR, _clients, _ctx, _registry, _run, capture_write_line, settings
from tests.markers.store_seeds import lock_marker

T = MarkerType
DECIDED_START_MS = 1_289_000
TWO_SECTIONS = detector_reads.CreditsTextResult(
    1_291.0,
    None,
    (),
    (),
    (),
    sections=(
        detector_reads.Section(1_100.0, 1_150.0, ("DIRECTED BY",)),
        detector_reads.Section(1_291.0, None, ("CAST",)),
    ),
)
SERVER_TYPES = [ServerType.PLEX, ServerType.EMBY, ServerType.JELLYFIN]
# The fake publisher takes its write behaviour (atomic or not, item files or none) from the publisher's name.


def online_agree():
    """SkipDB and IntroDB agree on the credits start: decided without the reader."""
    return _clients(
        skipdb=LookupResult("ok", (Candidate(T.CREDITS, 1_291_000, None, Source.SKIPDB),)),
        introdb=LookupResult("ok", (Candidate(T.CREDITS, DECIDED_START_MS, None, Source.INTRODB),)),
    )


def ctx_for(store, media, server_type=ServerType.PLEX, *, clients=None):
    return _ctx(
        store,
        _registry(media, server_type),
        settings_raw=settings(skipdb=True, introdb=True),
        detectors=(detector.credits_text_spec(),),
        clients=online_agree() if clients is None else clients,
    )


@pytest.fixture
def log_lines(monkeypatch):
    lines: list[str] = []
    capture_write_line(monkeypatch, lambda text, level="INFO": lines.append(text))
    return lines


def decided_credits(store, media):
    return store.get_markers(store.get_file(media).id)[T.CREDITS]


@pytest.mark.parametrize("server_type", SERVER_TYPES, ids=lambda t: t.value)
def test_decided_file_publishes_before_the_reader_reads(store, media, find, server_type):
    sid = f"{server_type.value}-1"
    publisher = ready_publisher_for(server_type)

    handed_on, _ = _run(ctx_for(store, media, server_type), media, {sid: publisher}, stage="check")

    assert handed_on is None  # still sent on for the read
    assert find.calls == []
    (call,) = publisher.write.call_args_list
    assert call.args[0] == f"item-{sid}"
    (sent,) = call.args[1]
    assert (sent.type, sent.start_ms, sent.decided_by) == (T.CREDITS, DECIDED_START_MS, ("introdb", "skipdb"))
    assert call.kwargs["previous"] == []  # nothing of ours on the item yet
    assert call.kwargs["duration_ms"] == DUR
    assert call.kwargs["canonical_path"] == media
    state = store.get_publish_state(store.get_file(media).id, sid)
    assert state.status == "written" and [m.start_ms for m in state.markers] == [DECIDED_START_MS]


@pytest.mark.parametrize("server_type", SERVER_TYPES, ids=lambda t: t.value)
def test_reader_answer_that_changes_nothing_publishes_nothing(store, media, find, log_lines, server_type):
    sid = f"{server_type.value}-1"
    ctx = ctx_for(store, media, server_type)
    publisher = ready_publisher_for(server_type)
    _run(ctx, media, {sid: publisher}, stage="check")
    assert publisher.write.call_count == 1
    find.answer = 1_289.75  # agrees with the decided start

    out, _ = _run(ctx, media, {sid: publisher}, stage="process")

    assert len(find.calls) == 1
    assert publisher.write.call_count == 1  # no second write
    assert out.outcome_key == FileOutcome.PUBLISHED.value
    assert [m.start_ms for m in decided_credits(store, media)] == [DECIDED_START_MS]
    assert log_lines[-2].endswith("Credit text: no change")


@pytest.mark.parametrize("server_type", SERVER_TYPES, ids=lambda t: t.value)
def test_reader_sections_republish_the_new_spans(store, media, find, log_lines, server_type):
    sid = f"{server_type.value}-1"
    ctx = ctx_for(store, media, server_type)
    publisher = ready_publisher_for(server_type)
    _run(ctx, media, {sid: publisher}, stage="check")
    find.answer = TWO_SECTIONS

    out, _ = _run(ctx, media, {sid: publisher}, stage="process")

    assert out.outcome_key == FileOutcome.PUBLISHED.value
    assert len(find.calls) == 1
    assert publisher.write.call_count == 2
    last = publisher.write.call_args
    assert [(m.start_ms, m.end_ms) for m in last.args[1]] == [(1_100_000, 1_150_000), (1_291_000, DUR)]
    assert [(m.start_ms, m.end_ms) for m in last.kwargs["previous"]] == [(DECIDED_START_MS, DUR)]
    assert last.kwargs["canonical_path"] == media
    assert log_lines[-2].endswith("Credit text: found 2 credits sections, markers updated")


def test_file_without_a_decided_answer_waits_for_the_reader(store, media, find):
    ctx = ctx_for(store, media, clients=_clients())  # no online answers, no chapters, no server markers
    publisher = ready_publisher()

    handed_on, _ = _run(ctx, media, {"plex-1": publisher}, stage="check")

    assert handed_on is None
    assert publisher.write.call_count == 0
    assert find.calls == []
    out, _ = _run(ctx, media, {"plex-1": publisher}, stage="process")
    assert out.outcome_key == FileOutcome.PUBLISHED.value
    (call,) = publisher.write.call_args_list
    assert call.args[1] == [Marker(T.CREDITS, 1_290_250, DUR, ("credits_text",))]


@pytest.mark.parametrize("force", [False, True], ids=["normal", "forced"])
def test_locked_credits_are_published_and_never_read(store, media, find, force):
    publisher = ready_publisher()
    _run(ctx_for(store, media), media, {"plex-1": publisher}, stage="check")
    locked = (Marker(T.CREDITS, 1_300_000, DUR, ("user",), locked=True),)
    lock_marker(store, store.get_file(media).id, locked)
    ctx = ctx_for(store, media)
    ctx.force = force

    out, _ = _run(ctx, media, {"plex-1": publisher}, stage="check")

    assert out is not None  # decided here: no worker
    assert find.calls == []
    assert publisher.write.call_args.args[1] == [Marker(T.CREDITS, 1_300_000, DUR, ("user",), locked=True)]
    assert decided_credits(store, media) == locked


@pytest.mark.parametrize(
    "error",
    [frames.FrameDecodeError("ffmpeg exited 1"), frames.DecodeTimeoutError("decoding timed out after 600 s")],
    ids=["failed", "timed_out"],
)
def test_failed_reader_read_keeps_the_published_answer(store, media, find, log_lines, error):
    ctx = ctx_for(store, media)
    publisher = ready_publisher()
    _run(ctx, media, {"plex-1": publisher}, stage="check")
    find.answer = error

    out, _ = _run(ctx, media, {"plex-1": publisher}, stage="process")

    assert len(find.calls) == 1
    assert publisher.write.call_count == 1  # the published answer stays, nothing is re-sent
    assert out.outcome_key == FileOutcome.PUBLISHED.value
    assert [m.start_ms for m in decided_credits(store, media)] == [DECIDED_START_MS]
    assert not any("markers updated" in line or line.endswith("no change") for line in log_lines)
    # The retry rules in ``detector_failures`` are unchanged: a read that failed on this file isn't asked again at
    # this version.
    again, _ = _run(ctx, media, {"plex-1": publisher}, stage="check")
    assert again is not None and len(find.calls) == 1


def test_the_job_log_shows_the_publish_then_the_readers_result(store, media, find, log_lines):
    ctx = ctx_for(store, media)
    publisher = {"plex-1": ready_publisher()}
    _run(ctx, media, publisher, stage="check")
    check_stage = list(log_lines)
    find.answer = 1_289.75
    _run(ctx, media, publisher, stage="process")

    sent = next(i for i, line in enumerate(check_stage) if "Sent credits" in line)
    waiting = next(i for i, line in enumerate(check_stage) if "reading the credits next" in line)
    assert sent < waiting
    after = log_lines[len(check_stage) :]
    reading = next(i for i, line in enumerate(after) if "Reading credit text" in line)
    assert reading < next(i for i, line in enumerate(after) if line.endswith("Credit text: no change"))


def test_early_publish_counts_as_published_once(store, media, find):
    ctx = ctx_for(store, media)
    publisher = {"plex-1": ready_publisher()}
    assert _run(ctx, media, publisher, stage="check")[0] is None
    find.answer = 1_289.75  # the read changes nothing

    out, _ = _run(ctx, media, publisher, stage="process")

    assert out.outcome_key == FileOutcome.PUBLISHED.value
    assert [r["status"] for r in out.publisher_rows] == ["markers_written"]
    assert ctx._sent == {"PLEX-1": 1}
    assert publisher["plex-1"].write.call_count == 1


def test_reader_change_after_early_publish_counts_once(store, media, find):
    ctx = ctx_for(store, media)
    publisher = {"plex-1": ready_publisher()}
    _run(ctx, media, publisher, stage="check")
    find.answer = TWO_SECTIONS

    out, _ = _run(ctx, media, publisher, stage="process")

    assert out.outcome_key == FileOutcome.PUBLISHED.value
    assert len(find.calls) == 1
    assert publisher["plex-1"].write.call_count == 2  # both writes happened
    assert ctx._sent == {"PLEX-1": 1}  # one file


def test_a_file_cancelled_after_its_early_publish_ends_published(store, media, find):
    ctx = ctx_for(store, media)
    publisher = {"plex-1": ready_publisher()}
    _run(ctx, media, publisher, stage="check")

    out, _ = _run(ctx, media, publisher, stage="process", cancel_check=lambda: True)

    assert out.outcome_key == FileOutcome.PUBLISHED.value
    assert [r["status"] for r in out.publisher_rows] == ["markers_written"]
    assert find.calls == []
    assert ctx._sent == {"PLEX-1": 1}  # counted by the early publish, once
    assert publisher["plex-1"].write.call_count == 1


def test_a_lock_made_between_the_stages_logs_no_read_result(store, media, find, log_lines):
    ctx = ctx_for(store, media)
    publisher = {"plex-1": ready_publisher()}
    _run(ctx, media, publisher, stage="check")
    locked = (Marker(T.CREDITS, 1_300_000, DUR, ("user",), locked=True),)
    lock_marker(store, store.get_file(media).id, locked)

    out, _ = _run(ctx, media, publisher, stage="process")

    assert find.calls == []
    assert out.outcome_key == FileOutcome.PUBLISHED.value
    assert not any("no change" in line or "markers updated" in line for line in log_lines)
    assert ctx._sent == {"PLEX-1": 1}


def test_an_early_write_that_fails_on_one_server_is_sent_by_the_worker_and_counted_once(store, media, find):
    registry = _registry(media, ServerType.PLEX, ServerType.JELLYFIN)
    ctx = _ctx(
        store,
        registry,
        settings_raw=settings(skipdb=True, introdb=True),
        detectors=(detector.credits_text_spec(),),
        clients=online_agree(),
    )
    plex, jellyfin = ready_publisher(), ready_publisher_for(ServerType.JELLYFIN)
    publishers = {"plex-1": plex, "jellyfin-1": jellyfin}
    plex.write.side_effect = RuntimeError("database is busy")
    _run(ctx, media, publishers, stage="check")
    plex.write.side_effect = plex.succeed
    find.answer = 1_289.75

    out, _ = _run(ctx, media, publishers, stage="process")

    assert out.outcome_key == FileOutcome.PUBLISHED.value
    assert {r["server_id"]: r["status"] for r in out.publisher_rows} == {
        "plex-1": "markers_written",
        "jellyfin-1": "markers_written",
    }
    assert plex.write.call_count == 2 and jellyfin.write.call_count == 1
    assert ctx._sent == {"PLEX-1": 1, "JELLYFIN-1": 1}


def _plex_database_busy(ctx, publisher):
    """The worker's capability check finds Plex's database busy (the job's cached answer has expired)."""
    ctx._capabilities.clear()
    publisher.capability.return_value = CapabilityReport(Capability.READY, "busy", {"db_busy": True})


def test_a_busy_database_at_the_worker_keeps_the_early_row_when_the_read_changed_nothing(store, media, find):
    ctx = ctx_for(store, media)
    publisher = ready_publisher()
    _run(ctx, media, {"plex-1": publisher}, stage="check")
    _plex_database_busy(ctx, publisher)
    find.answer = 1_289.75  # agrees with the decided start

    out, _ = _run(ctx, media, {"plex-1": publisher}, stage="process")

    assert out.outcome_key == FileOutcome.PUBLISHED.value
    assert [r["status"] for r in out.publisher_rows] == ["markers_written"]
    assert publisher.write.call_count == 1
    assert ctx._sent == {"PLEX-1": 1}


def test_a_busy_database_at_the_worker_fails_the_file_when_the_read_changed_the_markers(store, media, find):
    ctx = ctx_for(store, media)
    publisher = ready_publisher()
    _run(ctx, media, {"plex-1": publisher}, stage="check")
    _plex_database_busy(ctx, publisher)
    find.answer = TWO_SECTIONS

    out, _ = _run(ctx, media, {"plex-1": publisher}, stage="process")

    assert len(find.calls) == 1
    assert out.outcome_key != FileOutcome.PUBLISHED.value
    assert [r["status"] for r in out.publisher_rows] == ["failed"]  # not the early row: it is out of date
    assert publisher.write.call_count == 1
    assert ctx._sent == {"PLEX-1": 1}  # the early write did happen, once


def test_a_file_another_job_holds_at_the_worker_stage_waits_and_then_ends_published_with_one_write(store, media, find):
    ctx = ctx_for(store, media)
    publisher = {"plex-1": ready_publisher()}
    _run(ctx, media, publisher, stage="check")

    find.answer = 1_289.75  # agrees with the decided start

    with pipeline_item.PATH_LOCKS.hold(media), pytest.raises(FileMustWait) as raised:
        _run(ctx, media, publisher, stage="process")
    assert raised.value.ready() is True
    out, _ = _run(ctx, media, publisher, stage="process")

    assert out.outcome_key == FileOutcome.PUBLISHED.value
    assert [r["status"] for r in out.publisher_rows] == ["markers_written"]
    assert len(find.calls) == 1
    assert publisher["plex-1"].write.call_count == 1
    assert ctx._sent == {"PLEX-1": 1}


def test_a_file_a_paused_job_holds_keeps_what_was_sent_early_as_its_result(store, media, find):
    ctx = ctx_for(store, media)
    publisher = {"plex-1": ready_publisher()}
    _run(ctx, media, publisher, stage="check")

    with pipeline_item.PATH_LOCKS.hold(media), holding(("intro_credits", media), lambda: True):
        out, _ = _run(ctx, media, publisher, stage="process")

    assert out.outcome_key == FileOutcome.PUBLISHED.value
    assert [r["status"] for r in out.publisher_rows] == ["markers_written"]
    assert find.calls == []
    assert publisher["plex-1"].write.call_count == 1
    assert ctx._sent == {"PLEX-1": 1}
