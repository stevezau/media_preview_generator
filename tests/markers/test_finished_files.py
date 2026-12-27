"""What a job keeps about the files it finished, and what a restart makes of it."""

from types import SimpleNamespace

import pytest

from media_preview_generator.jobs.ledger import JobLedger, ledger_path
from media_preview_generator.markers.finished_files import FinishedFiles, skip_finished
from tests.markers.fakes import job_item

PUBLISHED = "markers_published"
FAILED = "failed"


class Store:
    """A markers store that knows every file but ``unknown``."""

    def __init__(self, *unknown):
        self.unknown = unknown

    def get_file(self, path):
        return None if path in self.unknown else SimpleNamespace(id=1)


@pytest.fixture
def finished(tmp_path):
    record = FinishedFiles(str(tmp_path), "j1")
    yield record
    record.close(ended=False)


def left(rows, *paths, store=None):
    """The paths of ``paths`` a restarted job still has to do."""
    items = [job_item(path) for path in paths]
    return [item.canonical_path for item in skip_finished(items, rows, store or Store()).items]


def test_a_reopened_record_has_each_files_latest_result(finished, tmp_path):
    finished.add("/m/a.mkv", "markers_waiting", [{"status": "markers_waiting", "message": "not indexed"}])
    finished.add("/m/a.mkv", PUBLISHED, [{"status": "markers_written", "verify_later": True, "server_id": "jf"}])
    finished.add("/m/b.mkv", "markers_none", None)
    finished.close(ended=False)

    again = FinishedFiles(str(tmp_path), "j1")
    try:
        assert again.rows() == [
            {
                "file": "/m/a.mkv",
                "outcome": PUBLISHED,
                "servers": [{"status": "markers_written", "verify_later": True}],
            },
            {"file": "/m/b.mkv", "outcome": "markers_none", "servers": []},
        ]
    finally:
        again.close(ended=False)


def test_an_ended_jobs_record_is_removed(finished, tmp_path):
    finished.add("/m/a.mkv", PUBLISHED, None)
    path = ledger_path(tmp_path, "j1")
    assert path.exists()

    finished.close(ended=True)

    assert list(path.parent.iterdir()) == []


def test_a_file_that_ends_after_its_job_is_not_saved(finished, tmp_path, loguru_caplog):
    finished.close(ended=False)

    finished.add("/m/late.mkv", PUBLISHED, None)

    reopened = JobLedger(tmp_path, "j1", synchronous="NORMAL")
    try:
        assert reopened.saved() == {}
    finally:
        reopened.close()
    assert not [r for r in loguru_caplog.records if r.levelname == "WARNING"]


def test_a_later_result_overrides_an_earlier_one():
    rows = [
        {"file": "/m/again.mkv", "outcome": PUBLISHED},
        {"file": "/m/done.mkv", "outcome": FAILED},
        {"file": "/m/again.mkv", "outcome": FAILED},
        {"file": "/m/done.mkv", "outcome": PUBLISHED},
    ]

    assert left(rows, "/m/again.mkv", "/m/done.mkv") == ["/m/again.mkv"]


def test_a_later_result_that_owes_no_check_clears_an_earlier_one_that_did():
    owes = {"file": "/m/a.mkv", "outcome": PUBLISHED, "servers": [{"verify_later": True}]}
    items = [job_item("/m/a.mkv")]

    assert skip_finished(items, [owes], Store()).to_verify == {"/m/a.mkv"}
    assert skip_finished(items, [owes, {"file": "/m/a.mkv", "outcome": PUBLISHED}], Store()).to_verify == set()


def test_a_file_the_store_does_not_know_runs_again():
    rows = [{"file": path, "outcome": PUBLISHED} for path in ("/m/a.mkv", "/m/b.mkv")]

    assert left(rows, "/m/a.mkv", "/m/b.mkv", store=Store("/m/b.mkv")) == ["/m/b.mkv"]


def test_a_record_that_cannot_be_opened_is_one_warning(tmp_path, loguru_caplog):
    (tmp_path / "job_loudness_resume").write_text("a file where the folder goes")

    record = FinishedFiles(str(tmp_path), "j1")
    record.add("/m/a.mkv", PUBLISHED, None)

    assert record.rows() == []
    record.close(ended=True)
    warnings = [r.getMessage() for r in loguru_caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1 and "Couldn't save which files job j1 finished" in warnings[0]


def test_a_full_disk_is_one_warning_and_the_job_goes_on(finished, loguru_caplog):
    finished.add("/m/before.mkv", PUBLISHED, None)
    finished._ledger._conn.execute("PRAGMA max_page_count=1")  # SQLite's own limit gives the error a full disk gives

    for name in ("a", "b"):
        finished.add(f"/m/{name * 9000}.mkv", PUBLISHED, None)

    warnings = [r.getMessage() for r in loguru_caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1 and "database or disk is full" in warnings[0]
    assert [row["file"] for row in finished.rows()] == ["/m/before.mkv"]


def test_a_name_sqlite_cannot_store_leaves_the_other_files_saved(finished):
    finished.add("/m/bad\udcff.mkv", PUBLISHED, None)
    finished.add("/m/good.mkv", PUBLISHED, None)

    assert [row["file"] for row in finished.rows()] == ["/m/good.mkv"]


@pytest.mark.parametrize("job_id", ["", "../settings", "a/b", "j1.sqlite3", None])
def test_a_job_id_that_could_leave_the_folder_is_refused(tmp_path, job_id):
    """The ID becomes a file name, and that file is deleted when the job ends."""
    with pytest.raises(ValueError, match="Invalid job ID"):
        ledger_path(tmp_path, job_id)
