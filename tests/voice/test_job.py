"""The voice activity job's check and worker stages (voice.job): which files need work, what is analysed once and
written to each server, and how a track ffmpeg can't decode is passed over."""

from __future__ import annotations

import hashlib
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from media_preview_generator.audio_jobs import kind as audio_kind
from media_preview_generator.library_health.models import Feature
from media_preview_generator.markers.outcomes import FileOutcome
from media_preview_generator.markers.publishers.base import Capability, DatabaseBusyError, PublishError
from media_preview_generator.markers.publishers.plex_db import decode_extra_data, encode_extra_data
from media_preview_generator.output.plex_hash import calculate_plex_hash
from media_preview_generator.processing.types import ProcessableItem
from media_preview_generator.results_versions import registry
from media_preview_generator.servers.base import Library, ServerConfig, ServerType
from media_preview_generator.voice import analyze, job, plex_db, written
from media_preview_generator.voice import blob as voice_blob
from media_preview_generator.voice.plex_db import MARK_FIELD
from tests.voice.conftest import SECONDS, execute, make_blob, query


def _cfg(server_id: str = "plex1") -> ServerConfig:
    return ServerConfig(
        id=server_id,
        type=ServerType.PLEX,
        name=f"Plex {server_id}",
        enabled=True,
        url="http://plex",
        auth={},
        libraries=[Library(id="1", name="Movies", remote_paths=("/data/movies",), enabled=True, kind="movie")],
        voice={"enabled": True, "library_ids": None},
    )


class Env:
    """One local file listed in a Plex library, a context with that Plex, and the analysis and bookkeeping seams."""

    def __init__(self, plex, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.plex = plex
        self.path = tmp_path / "media" / "Film (2020).mkv"
        self.path.parent.mkdir()
        self.path.write_bytes(b"x" * 100)
        self.point_part_at(plex, self.path)
        self.cfgs = [_cfg()]
        plex.db.verify_parts = MagicMock()
        self.ctx = job.VoiceContext(registry=MagicMock(), ffmpeg="ffmpeg")
        self.add_server("plex1", plex.db)
        self.analysed: list[tuple[int, int]] = []
        self.lines: list[str] = []
        self.levels: dict[str, str] = {}
        self.failures: list[tuple] = []
        self.cleared: list[tuple] = []
        self.run_error: dict[int, Exception] = {}
        monkeypatch.setattr(job, "owners", lambda path, registry, server_id=None: list(self.cfgs))
        monkeypatch.setattr(job.analyze, "run", self._run)
        monkeypatch.setattr(job, "loudness_nice_level", lambda: 10)
        monkeypatch.setattr(job, "write_line", self._write_line)
        monkeypatch.setattr(job, "record_failure", lambda *args: self.failures.append(args))
        monkeypatch.setattr(job, "clear_failure", lambda *args: self.cleared.append(args))

    @staticmethod
    def point_part_at(plex, path: Path) -> None:
        execute(
            plex.lib,
            "UPDATE media_parts SET file = ?, hash = ?, size = ? WHERE id = 1",
            (str(path), calculate_plex_hash(str(path)), path.stat().st_size),
        )

    def add_server(self, server_id: str, db) -> None:
        self.ctx._dbs[server_id] = db
        self.ctx._ready[server_id] = ("", time.monotonic())

    def _write_line(self, text: str, level: str = "INFO") -> None:
        self.lines.append(text)
        self.levels[text] = level

    def _run(self, ffmpeg, path, index, n_seconds, *, on_progress=None, **kwargs):
        self.analysed.append((index, n_seconds))
        error = self.run_error.get(index)
        if error is not None:
            raise error
        if on_progress is not None:
            on_progress(n_seconds / 2)
        return [second in (2, 3, 4) for second in range(n_seconds)]

    @property
    def item(self) -> ProcessableItem:
        return ProcessableItem(canonical_path=str(self.path), server_id="", title="Film")

    def check(self):
        return job.check_item(self.item, ctx=self.ctx)

    def process(self, **kwargs):
        return job.process_item(self.item, ctx=self.ctx, **kwargs)

    def blobs(self) -> list[tuple]:
        return query(self.plex.blobs, "SELECT linked_id, blob FROM blobs")


@pytest.fixture(autouse=True)
def _own_config_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("CONFIG_DIR", str(tmp_path / "config"))
    (tmp_path / "config").mkdir()


@pytest.fixture
def env(plex, tmp_path, monkeypatch) -> Env:
    # The redo tests count up from this version, whatever the app's own is by then.
    monkeypatch.setattr(registry, "VOICE_VERSION", 1)
    return Env(plex, tmp_path, monkeypatch)


def _mark(plex, fields: dict) -> None:
    execute(plex.lib, "UPDATE media_parts SET extra_data = ? WHERE id = 1", (encode_extra_data(fields),))


def _add_blob(plex) -> None:
    execute(
        plex.blobs,
        "INSERT INTO blobs (blob, linked_type, linked_id, linked_guid, created_at, blob_type) "
        "VALUES (?, 'media_part', 1, NULL, 5, 8)",
        (make_blob(),),
    )


# -- the check stage ------------------------------------------------------------------------------------------------


def test_check_skips_done_part(env):
    _mark(env.plex, {MARK_FIELD: "2"})
    _add_blob(env.plex)
    outcome = env.check()
    assert outcome.outcome_key == job.UP_TO_DATE
    assert [(row["server_id"], row["status"]) for row in outcome.publisher_rows] == [("plex1", job.UP_TO_DATE)]


def test_check_includes_mark_without_blob(env):
    _mark(env.plex, {MARK_FIELD: "2"})
    assert env.check() is None


def test_check_includes_blob_without_mark(env):
    _add_blob(env.plex)
    assert env.check() is None


def test_check_includes_plex_errored_part(env):
    _mark(env.plex, {"pv:vadErrorCount": "3"})
    assert env.check() is None


def test_check_one_blob_query_for_many_files(env, monkeypatch):
    _mark(env.plex, {MARK_FIELD: "2"})
    _add_blob(env.plex)
    queries = []
    real = plex_db.blob_part_ids
    monkeypatch.setattr(plex_db, "blob_part_ids", lambda db, **kw: queries.append(1) or real(db, **kw))
    assert [env.check().outcome_key for _ in range(5)] == [job.UP_TO_DATE] * 5
    assert len(queries) == 1
    # A minute later the list is read again, so a blob another job wrote shows.
    env.ctx._blob_ids["plex1"] = (env.ctx._blob_ids["plex1"][0], time.monotonic() - job.RECHECK_S - 1)
    env.check()
    assert len(queries) == 2


def test_no_owners(env):
    env.cfgs.clear()
    outcome = env.check()
    assert outcome.outcome_key == job.NO_OWNERS
    assert "voice activity" in outcome.message


def test_not_in_plex_waiting(env, tmp_path):
    other = tmp_path / "media" / "New (2021).mkv"
    other.write_bytes(b"y")
    outcome = job.check_item(ProcessableItem(canonical_path=str(other), server_id="", title="New"), ctx=env.ctx)
    assert outcome.outcome_key == job.NOT_IN_LIBRARY
    env.ctx.registry.get.return_value.trigger_refresh.assert_called_once_with(item_id=None, remote_path=str(other))


@pytest.mark.parametrize(
    ("metadata_type", "message"),
    [
        (12, "Extras aren't analyzed for voice activity"),
        (10, "Music isn't analyzed for voice activity"),
        (18, "This kind of item isn't analyzed for voice activity"),
    ],
    ids=["extra", "music", "another-type"],
)
def test_types_plex_doesnt_analyse_are_skipped(env, metadata_type, message):
    execute(env.plex.lib, "UPDATE metadata_items SET metadata_type = ? WHERE id = 1", (metadata_type,))
    outcome = env.check()
    assert (outcome.outcome_key, outcome.message) == (job.SKIPPED, message)


def test_an_extra_plex_doesnt_list_is_skipped_without_asking_for_a_scan(env, tmp_path):
    trailer = tmp_path / "media" / "Trailers" / "Film (2020).mkv"
    trailer.parent.mkdir()
    trailer.write_bytes(b"y")
    outcome = job.check_item(ProcessableItem(canonical_path=str(trailer), server_id="", title="Film"), ctx=env.ctx)
    assert (outcome.outcome_key, outcome.message) == (job.SKIPPED, job.EXTRAS_NOT_ANALYSED)
    env.ctx.registry.get.return_value.trigger_refresh.assert_not_called()


def test_no_audio_is_up_to_date_as_for_loudness(env):
    execute(env.plex.lib, "DELETE FROM media_streams WHERE stream_type_id = 2")
    outcome = env.check()
    assert (outcome.outcome_key, outcome.message) == (job.UP_TO_DATE, "No audio track")
    assert env.process().outcome_key == job.UP_TO_DATE
    assert env.analysed == []


@pytest.mark.parametrize("with_blob", [False, True])
def test_a_newer_mark_is_not_ours_to_touch(env, with_blob):
    _mark(env.plex, {MARK_FIELD: "3"})
    if with_blob:
        _add_blob(env.plex)
    before = env.blobs()
    assert env.check().outcome_key == job.UP_TO_DATE
    assert env.process().outcome_key == job.UP_TO_DATE
    assert env.analysed == [] and env.blobs() == before


def test_a_read_back_problem_still_records_the_write(env, monkeypatch):
    monkeypatch.setattr(plex_db, "_read_back", lambda *a, **k: "Plex's database doesn't show the mark")
    outcome = env.process()
    assert outcome.outcome_key == job.FAILED and "doesn't show the mark" in outcome.message
    [(part_id, blob)] = env.blobs()
    assert written.read_records()[("plex1", calculate_plex_hash(str(env.path)))] == (
        registry.VOICE_VERSION,
        hashlib.sha256(blob).hexdigest(),
    )
    assert part_id == 1


def test_null_duration_waiting(env):
    execute(env.plex.lib, "UPDATE media_items SET duration = NULL WHERE id = 1")
    outcome = env.check()
    assert outcome.outcome_key == job.WAITING
    assert "length" in outcome.message


@pytest.mark.parametrize(
    ("replaced", "key"),
    [(None, job.FILE_NOT_FOUND), ("Skipped: replaced by a newer file (Film 1080p.mkv)", job.SOURCE_GONE)],
    ids=["may still be copying in", "a newer file replaced it"],
)
def test_file_not_on_disk(env, monkeypatch, replaced, key):
    env.path.unlink()
    monkeypatch.setattr(audio_kind, "source_replaced_reason", lambda path, registry: replaced)
    assert env.check().outcome_key == key


def test_a_file_an_import_webhook_deleted_is_not_retried(env):
    env.path.unlink()
    env.ctx.deleted_paths = frozenset({str(env.path)})
    outcome = env.check()
    assert outcome.outcome_key == job.SOURCE_GONE
    assert env.lines == [f"Film (2020) · {outcome.message}"]


def test_outcome_keys_are_the_shared_names():
    assert job.OUTCOME_KEYS == (
        "voice_written",
        "voice_up_to_date",
        "voice_no_owners",
        "voice_not_in_library",
        "voice_waiting",
        "voice_skipped",
        FileOutcome.FILE_NOT_FOUND.value,
        FileOutcome.SOURCE_GONE.value,
        FileOutcome.FAILED.value,
    )


# -- the worker stage -----------------------------------------------------------------------------------------------


def test_helpers_still_stuck_from_earlier_files_keep_the_file_for_the_retry(env, monkeypatch):
    stalled = job.analyze.VoiceStalled("Not analyzing ep.mkv: 2 earlier helpers are still stuck reading their files")
    monkeypatch.setattr(job.analyze, "run", MagicMock(side_effect=stalled))

    outcome = env.process()

    assert outcome.outcome_key == job.WAITING
    assert "still stuck reading their files" in outcome.message
    assert env.blobs() == []


def test_process_writes_blob_mark_and_records_it(env):
    outcome = env.process()
    assert outcome.outcome_key == job.WRITTEN
    assert env.analysed == [(2, SECONDS)]
    ((part_id, stored),) = env.blobs()
    assert part_id == 1
    assert voice_blob.decode(stored) == [second in (2, 3, 4) for second in range(SECONDS)]
    fields = decode_extra_data(query(env.plex.lib, "SELECT extra_data FROM media_parts WHERE id = 1")[0][0])[0]
    assert fields[MARK_FIELD] == "2"
    env.plex.db.verify_parts.assert_called_once()
    assert written.read_records() == {
        ("plex1", calculate_plex_hash(str(env.path))): (1, hashlib.sha256(stored).hexdigest())
    }
    assert env.cleared == [((Feature.VOICE,), str(env.path))]
    assert env.failures == []


def test_process_job_log_has_one_line_per_step(env):
    env.process()
    title = "Film (2020)"
    assert env.lines == [
        f"{title} · Analyzing audio track 2 (ac3, en-US), the first track in the Plex owner's audio language",
        f"{title} · Analyzed 10 s of audio, 30% speech",
        f"{title} · [Plex plex1] Wrote voice activity",
    ]


def test_check_after_process_is_up_to_date(env):
    env.process()
    env.ctx._blob_ids.clear()
    assert env.check().outcome_key == job.UP_TO_DATE


def test_process_reports_progress(env):
    reports = []
    env.process(progress_callback=lambda *args: reports.append(args), phase_callback=lambda text: None)
    assert reports and reports[0][0] == 50.0 and reports[0][1:3] == (SECONDS / 2, SECONDS)


def _progress_reports(monkeypatch, steps, seconds=3600):
    """The worker reports for analysis progress at (wall clock, audio seconds) steps."""
    clock = {"now": 1000.0}
    monkeypatch.setattr(job.time, "monotonic", lambda: clock["now"])
    reports = []
    run = job._FileRun(MagicMock(), "/m/film.mkv", None, None, lambda *args: reports.append(args))
    report = run._progress(seconds)
    for at, audio_s in steps:
        clock["now"] = 1000.0 + at
        report(audio_s)
    return reports


def test_progress_shows_speed_and_time_left_once_measurable(monkeypatch):
    # The Dashboard showed "Speed 0.0x, ETA -" for every voice activity file.
    first, second = _progress_reports(monkeypatch, [(0, 100), (10, 600)])
    assert first[3] is None and first[4] is None  # nothing to measure yet: no made-up 0.0x
    assert second[3] == "50.0x"
    assert second[4] == pytest.approx((3600 - 600) / 50)


def test_progress_speed_follows_the_recent_rate(monkeypatch):
    # After a pause (no reports for 30 s) the speed comes back within one window, not averaged over the whole file.
    reports = _progress_reports(monkeypatch, [(0, 0), (10, 2000), (40, 2100), (45, 2600), (51, 3200)])
    assert reports[1][3] == "200.0x"
    assert reports[-1][3] == "100.0x"


@pytest.mark.parametrize(
    "steps",
    [
        [(0, 100), (0, 200)],  # two reports at one instant
        [(0, 100), (0.005, 900)],  # a burst from the node: milliseconds apart
        [(0, 500), (5, 400)],  # progress going backwards
    ],
)
def test_progress_never_shows_a_made_up_speed(monkeypatch, steps):
    assert all(report[3] is None and report[4] is None for report in _progress_reports(monkeypatch, steps))


def test_progress_shows_a_speed_from_two_seconds_of_measuring(monkeypatch):
    assert _progress_reports(monkeypatch, [(0, 0), (1.9, 190)])[1][3] is None
    assert _progress_reports(monkeypatch, [(0, 0), (2.0, 200)])[1][3] == "100.0x"


def test_process_done_part_is_up_to_date(env):
    env.process()
    env.analysed.clear()
    env.ctx._blob_ids.clear()
    # Another job finished first: the check said work, the write finds it done.
    env.ctx._blob_ids["plex1"] = (frozenset(), time.monotonic())
    outcome = env.process()
    assert outcome.outcome_key == job.UP_TO_DATE


def test_process_cancelled_before_start(env):
    outcome = env.process(cancel_check=lambda: True)
    assert outcome.outcome_key == job.FAILED
    assert env.analysed == []


def _clone_server(env, tmp_path, server_id: str, *, selected_stream: int | None = None):
    import shutil

    folder = tmp_path / server_id
    folder.mkdir()
    lib, blobs = folder / "library.db", folder / "blobs.db"
    shutil.copy(env.plex.lib, lib)
    shutil.copy(env.plex.blobs, blobs)
    if selected_stream is not None:
        execute(
            lib,
            "INSERT INTO media_part_settings (account_id, media_part_id, selected_audio_stream_id) VALUES (1, 1, ?)",
            (selected_stream,),
        )
    from media_preview_generator.markers.publishers.plex_db import LocalPlexDb
    from tests.voice.conftest import ReadyVoiceDb

    db = ReadyVoiceDb(lambda: str(lib), label=server_id)
    db.blobs = LocalPlexDb(lambda: str(blobs), label=server_id)
    db.verify_parts = MagicMock()
    env.cfgs.append(_cfg(server_id))
    env.add_server(server_id, db)
    return db, blobs


def test_two_servers_same_track_analysed_once(env, tmp_path):
    _db, blobs2 = _clone_server(env, tmp_path, "plex2")
    outcome = env.process()
    assert outcome.outcome_key == job.WRITTEN
    assert env.analysed == [(2, SECONDS)]
    assert [row["server_id"] for row in outcome.publisher_rows] == ["plex1", "plex2"]
    assert len(query(blobs2, "SELECT id FROM blobs")) == 1 and len(env.blobs()) == 1


def test_two_servers_different_track_analysed_twice(env, tmp_path):
    _clone_server(env, tmp_path, "plex2", selected_stream=11)
    env.process()
    assert sorted(env.analysed) == [(1, SECONDS), (2, SECONDS)]


@pytest.mark.parametrize("placed", [True, False], ids=["worker node", "local"])
def test_runs_on_worker_node_when_placed(env, monkeypatch, placed):
    remote_calls = []

    def remote(ffmpeg, path, index, n_seconds, **kwargs):
        remote_calls.append((path, index, n_seconds, kwargs["nice_level"], kwargs["timeout_s"]))
        return [False] * n_seconds

    monkeypatch.setattr(job.remote_ops, "voice_run", remote)
    monkeypatch.setattr(job, "current_placement", lambda: object() if placed else None)
    outcome = env.process()
    assert outcome.outcome_key == job.WRITTEN
    if placed:
        assert remote_calls == [(str(env.path), 2, SECONDS, 10, analyze.MIN_TIMEOUT_S)]
        assert env.analysed == []
    else:
        assert remote_calls == [] and env.analysed == [(2, SECONDS)]


def test_helper_failure_records_library_health_failure(env):
    env.run_error[2] = analyze.VoiceError("Voice activity analysis of Film failed: model missing")
    outcome = env.process()
    assert outcome.outcome_key == job.FAILED
    assert env.failures == [((Feature.VOICE,), str(env.path), outcome.message)]
    assert env.blobs() == []


@pytest.mark.parametrize("error", [analyze.VoiceCancelled("cancelled"), analyze.VoiceTimeout("timed out")])
def test_cancel_and_timeout_record_no_failure(env, error):
    env.run_error[2] = error
    assert env.process().outcome_key == job.FAILED
    assert env.failures == []


def test_a_file_that_changes_while_plex_confirms_the_write_is_retried(env):
    env.plex.db.verify_parts.side_effect = lambda parts: env.path.write_bytes(b"replaced" * 50)
    outcome = env.process()
    assert outcome.outcome_key == job.WAITING
    assert env.failures == []


def test_busy_db_waiting(env, monkeypatch):
    def busy(*args, **kwargs):
        raise DatabaseBusyError("Plex's database is busy", state=Capability.UNREACHABLE)

    monkeypatch.setattr(plex_db, "write_part", busy)
    assert env.process().outcome_key == job.WAITING


def test_audio_file_changed_after_analysis_waits(env, monkeypatch):
    original = env._run

    def change_then_run(*args, **kwargs):
        bits = original(*args, **kwargs)
        env.path.write_bytes(b"changed" * 50)
        return bits

    monkeypatch.setattr(job.analyze, "run", change_then_run)
    outcome = env.process()
    assert outcome.outcome_key == job.WAITING
    assert env.blobs() == []


@pytest.mark.parametrize(
    ("state", "key"), [(Capability.UNREACHABLE, job.WAITING), (Capability.MISCONFIGURED, job.FAILED)]
)
def test_verify_not_shown_fails(env, state, key):
    env.plex.db.verify_parts.side_effect = PublishError("Plex doesn't show it yet", state=state)
    outcome = env.process()
    assert outcome.outcome_key == key
    assert env.cleared == []


def test_redo_older_replaces_only_own_blob(env, monkeypatch):
    env.process()
    part_hash = calculate_plex_hash(str(env.path))
    # An older results version of this app's own blob: redone.
    monkeypatch.setattr(registry, "VOICE_VERSION", 2)
    env.ctx.redo_older = True
    env.ctx._blob_ids.clear()
    env.ctx._records = None
    env.analysed.clear()
    assert env.check() is None
    assert env.process().outcome_key == job.WRITTEN
    assert env.analysed == [(2, SECONDS)]
    assert written.read_records()[("plex1", part_hash)][0] == 2
    # A blob Plex wrote since is left alone, and its record is dropped so it isn't tried again.
    monkeypatch.setattr(registry, "VOICE_VERSION", 3)
    execute(env.plex.blobs, "UPDATE blobs SET blob = ?", (make_blob(speech=(0,)),))
    env.ctx._records = None
    env.analysed.clear()
    env.ctx._blob_ids.clear()
    outcome = env.process()
    assert outcome.outcome_key == job.UP_TO_DATE
    assert voice_blob.decode(env.blobs()[0][1])[:2] == [True, False]
    assert ("plex1", part_hash) not in written.read_records()


# -- a file with several parts ----------------------------------------------------------------------------------------


def _add_second_part(env) -> None:
    execute(
        env.plex.lib,
        "INSERT INTO media_parts (id, media_item_id, file, hash, size) "
        "SELECT 2, media_item_id, file, hash, size FROM media_parts WHERE id = 1",
    )
    execute(
        env.plex.lib,
        'INSERT INTO media_streams (id, stream_type_id, "index", codec, language, media_part_id, media_item_id) '
        "VALUES (31, 2, 2, 'ac3', 'en-US', 2, 1)",
    )


def test_every_part_of_a_file_is_written(env):
    _add_second_part(env)
    outcome = env.process()
    assert outcome.outcome_key == job.WRITTEN
    assert [row["message"] for row in outcome.publisher_rows] == ["Voice activity written for 2 parts"]
    assert sorted(part_id for part_id, _ in env.blobs()) == [1, 2]


def test_a_failed_part_beside_a_busy_one_is_retried(env, monkeypatch):
    _add_second_part(env)

    def write(db, part_id, *args, **kwargs):
        if part_id == 1:
            raise PublishError("that part can't be written", state=Capability.UNSUPPORTED_SCHEMA)
        raise DatabaseBusyError("Plex's database is busy", state=Capability.UNREACHABLE)

    monkeypatch.setattr(plex_db, "write_part", write)
    outcome = env.process()
    assert outcome.outcome_key == job.FAILED
    (row,) = outcome.publisher_rows
    assert row["message"] == "that part can't be written; Plex's database is busy"
    assert row["retryable"] is True


def test_a_cancel_between_parts_stops_before_the_next_one(env, monkeypatch):
    _add_second_part(env)
    cancelled = []
    real = plex_db.write_part

    def write_then_cancel(*args, **kwargs):
        written_now = real(*args, **kwargs)
        cancelled.append(True)
        return written_now

    monkeypatch.setattr(plex_db, "write_part", write_then_cancel)
    outcome = env.process(cancel_check=lambda: bool(cancelled))
    assert outcome.outcome_key == job.FAILED
    assert [row["message"] for row in outcome.publisher_rows] == ["cancelled before part 2"]
    assert [part_id for part_id, _ in env.blobs()] == [1]


# -- records are per server; a row from before that is legacy ('') -----------------------------------------------------


def _redo_at_version_2(env, monkeypatch) -> None:
    monkeypatch.setattr(registry, "VOICE_VERSION", 2)
    env.ctx.redo_older = True
    env.ctx._blob_ids.clear()
    env.ctx._records = None
    env.analysed.clear()


def _serve_as(env, server_id: str) -> None:
    env.cfgs = [_cfg(server_id)]
    env.add_server(server_id, env.plex.db)


@pytest.mark.parametrize("server_id", ["plex1", "plex2"])
def test_redo_uses_legacy_row_for_either_server(env, monkeypatch, server_id):
    env.process()
    (_, own_blob) = env.blobs()[0]
    part_hash = calculate_plex_hash(str(env.path))
    written.forget("plex1", [part_hash])
    written.record("", part_hash, hashlib.sha256(own_blob).hexdigest())
    _redo_at_version_2(env, monkeypatch)
    _serve_as(env, server_id)
    assert env.check() is None
    assert env.process().outcome_key == job.WRITTEN
    records = written.read_records()
    assert records[(server_id, part_hash)][0] == 2
    assert records[("", part_hash)][0] == 1  # the other server may still need it: left for the end of the redo


def test_legacy_row_with_a_blob_that_isnt_the_apps_is_not_replaced(env, monkeypatch):
    """Library safety rule 1 (voice activity output: only blobs this app wrote) and rule 4 (delete only what this app
    made). A legacy row names a blob by sha256; Plex's blob is rewritten only when it is exactly that one."""
    env.process()
    part_hash = calculate_plex_hash(str(env.path))
    written.forget("plex1", [part_hash])
    execute(env.plex.blobs, "UPDATE blobs SET blob = ?", (make_blob(speech=(0,)),))  # Plex's own, since
    plex_blob = env.blobs()[0][1]
    written.record("", part_hash, hashlib.sha256(b"what the app wrote").hexdigest())
    _redo_at_version_2(env, monkeypatch)
    assert env.process().outcome_key == job.UP_TO_DATE
    assert env.blobs()[0][1] == plex_blob
    # The legacy row stays (another server may own it); this server gets a sentinel row of its own.
    assert set(written.read_records()) == {("", part_hash), ("plex1", part_hash)}


def test_a_refused_own_row_with_a_legacy_row_is_replaced_by_the_sentinel(env, monkeypatch):
    """The own row is not just dropped: the redo would then fall back to the legacy row and analyse again."""
    env.process()
    part_hash = calculate_plex_hash(str(env.path))
    written.record("", part_hash, hashlib.sha256(b"what the app wrote").hexdigest())
    execute(env.plex.blobs, "UPDATE blobs SET blob = ?", (make_blob(speech=(0,)),))  # Plex's own, since
    plex_blob = env.blobs()[0][1]
    _redo_at_version_2(env, monkeypatch)
    assert env.process().outcome_key == job.UP_TO_DATE
    assert written.read_records()[("plex1", part_hash)] == (2, "")
    env.analysed.clear()
    _redo_at_version_2(env, monkeypatch)
    assert env.process().outcome_key == job.UP_TO_DATE
    assert env.analysed == []
    assert env.blobs()[0][1] == plex_blob


def test_a_refused_legacy_row_is_remembered_so_later_redos_skip_the_part(env, monkeypatch):
    """The refusal leaves an own row at the current version with a sha that matches nothing: this server's lookup stops
    at it, while the other server still uses the legacy row."""
    env.process()
    part_hash = calculate_plex_hash(str(env.path))
    written.forget("plex1", [part_hash])
    execute(env.plex.blobs, "UPDATE blobs SET blob = ?", (make_blob(speech=(0,)),))  # Plex's own, since
    plex_blob = env.blobs()[0][1]
    written.record("", part_hash, hashlib.sha256(b"what the app wrote").hexdigest())
    _redo_at_version_2(env, monkeypatch)
    assert env.process().outcome_key == job.UP_TO_DATE
    assert written.read_records()[("plex1", part_hash)] == (2, "")
    env.analysed.clear()
    _redo_at_version_2(env, monkeypatch)
    assert env.process().outcome_key == job.UP_TO_DATE
    assert env.analysed == []  # nothing analysed again for this part on this server
    assert env.blobs()[0][1] == plex_blob
    assert written.read_records()[("", part_hash)][0] == 1  # still there for the other server
    other = env.ctx.replace_own(_cfg("plex2"), MagicMock(part_hash=part_hash))
    assert other == hashlib.sha256(b"what the app wrote").hexdigest()  # the other server still uses the legacy row


def test_a_sentinel_row_from_an_older_version_asks_for_no_replacement(env, monkeypatch):
    env.process()
    part_hash = calculate_plex_hash(str(env.path))
    written.record("plex1", part_hash, "")
    monkeypatch.setattr(registry, "VOICE_VERSION", 3)  # the sentinel is now older than the app
    env.ctx.redo_older = True
    env.ctx._records = None
    assert env.ctx.replace_own(env.cfgs[0], MagicMock(part_hash=part_hash)) is None


def test_forgetting_on_server_a_leaves_server_bs_redo_working(env, monkeypatch):
    env.process()
    (_, own_blob) = env.blobs()[0]
    part_hash = calculate_plex_hash(str(env.path))
    written.forget("plex1", [part_hash])
    written.record("plex1", part_hash, hashlib.sha256(b"not the blob server A holds").hexdigest())
    written.record("plex2", part_hash, hashlib.sha256(own_blob).hexdigest())
    _redo_at_version_2(env, monkeypatch)
    assert env.process().outcome_key == job.UP_TO_DATE  # server A: not its blob, so its record goes
    assert set(written.read_records()) == {("plex2", part_hash)}
    _redo_at_version_2(env, monkeypatch)
    _serve_as(env, "plex2")
    assert env.process().outcome_key == job.WRITTEN
    assert written.read_records()[("plex2", part_hash)][0] == 2


def test_without_redo_an_older_record_is_not_redone(env, monkeypatch):
    env.process()
    monkeypatch.setattr(registry, "VOICE_VERSION", 2)
    env.ctx._blob_ids.clear()
    assert env.check().outcome_key == job.UP_TO_DATE


# -- a track ffmpeg can't decode -------------------------------------------------------------------------------------


def _tracks(env, rows):
    execute(env.plex.lib, "DELETE FROM media_streams WHERE stream_type_id = 2")
    for stream_id, index, codec, language in rows:
        execute(
            env.plex.lib,
            'INSERT INTO media_streams (id, stream_type_id, "index", codec, language, media_part_id, media_item_id) '
            "VALUES (?, 2, ?, ?, ?, 1, 1)",
            (stream_id, index, codec, language),
        )
    execute(env.plex.lib, "UPDATE accounts SET default_audio_language = 'zh' WHERE id = 1")


NO_DECODER = analyze.VoiceNoDecoder("Voice activity analysis of Film failed: Error binding filtergraph inputs/outputs")


def test_undecodable_first_track_falls_back_to_same_language(env):
    # The real case: Audio Vivid first, then EAC3 and AAC, all Chinese.
    _tracks(env, [(11, 1, "av3a", "chi"), (12, 2, "eac3", "chi"), (13, 3, "aac", "chi")])
    env.run_error[1] = NO_DECODER
    outcome = env.process()
    assert outcome.outcome_key == job.WRITTEN
    assert env.analysed == [(1, SECONDS), (2, SECONDS)]
    (line,) = [line for line in env.lines if "can't decode audio track 1 (av3a)" in line]
    assert "audio track 2 (eac3, chi)" in line
    # A fallback that works is information; WARNING lines are for something the user should look at.
    assert env.levels[line] == "INFO"
    assert len(env.blobs()) == 1


def test_undecodable_track_prefers_the_same_language_before_the_rest(env):
    _tracks(env, [(11, 1, "av3a", "chi"), (12, 2, "aac", "eng"), (13, 3, "eac3", "chi")])
    env.run_error[1] = NO_DECODER
    env.process()
    assert env.analysed == [(1, SECONDS), (3, SECONDS)]


def test_undecodable_chosen_track_falls_back_to_the_rest_in_order(env):
    _tracks(env, [(11, 1, "av3a", "chi"), (12, 2, "aac", "eng"), (13, 3, "eac3", "fre")])
    env.run_error[1] = NO_DECODER
    env.run_error[2] = NO_DECODER
    env.process()
    assert env.analysed == [(1, SECONDS), (2, SECONDS), (3, SECONDS)]


def test_every_track_undecodable_fails_and_records_the_failure(env):
    _tracks(env, [(11, 1, "av3a", "chi"), (12, 2, "dts", "chi")])
    env.run_error[1] = env.run_error[2] = NO_DECODER
    outcome = env.process()
    assert outcome.outcome_key == job.FAILED
    assert env.analysed == [(1, SECONDS), (2, SECONDS)]
    assert len(env.failures) == 1
    assert env.blobs() == []


def test_other_ffmpeg_error_does_not_fall_back(env):
    _tracks(env, [(11, 1, "aac", "chi"), (12, 2, "eac3", "chi")])
    env.run_error[1] = analyze.VoiceError("Voice activity analysis of Film failed: Invalid data found")
    outcome = env.process()
    assert outcome.outcome_key == job.FAILED
    assert env.analysed == [(1, SECONDS)]


def test_undecodable_track_is_not_retried_for_a_second_server(env, tmp_path):
    _tracks(env, [(11, 1, "av3a", "chi"), (12, 2, "eac3", "chi")])
    _db, blobs2 = _clone_server(env, tmp_path, "plex2")
    env.run_error[1] = NO_DECODER
    outcome = env.process()
    assert env.analysed == [(1, SECONDS), (2, SECONDS)]
    assert outcome.outcome_key == job.WRITTEN
    assert [(row["server_id"], row["status"]) for row in outcome.publisher_rows] == [
        ("plex1", job.WRITTEN),
        ("plex2", job.WRITTEN),
    ]
    assert len(query(blobs2, "SELECT id FROM blobs")) == 1 and len(env.blobs()) == 1


@pytest.mark.parametrize("placed", [True, False], ids=["worker node", "local"])
@pytest.mark.parametrize("own", [True, False], ids=["job freeze check", "worker pause check"])
def test_the_job_freeze_check_reaches_the_analysis(env, monkeypatch, placed, own):
    seen = {}

    def spy(ffmpeg, path, index, n_seconds, **kwargs):
        seen.update(kwargs)
        return [False] * n_seconds

    freeze, worker_pause = (lambda: True), (lambda: False)
    env.ctx.freeze_check = freeze if own else None
    monkeypatch.setattr(job.remote_ops, "voice_run", spy)
    monkeypatch.setattr(job.analyze, "run", spy)
    monkeypatch.setattr(job, "current_placement", lambda: object() if placed else None)
    env.process(pause_check=worker_pause)
    assert seen["pause_check"] is (freeze if own else worker_pause)
