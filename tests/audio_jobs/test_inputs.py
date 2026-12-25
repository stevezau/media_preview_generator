"""Large loudness selections stay exact and durable without inflating job updates."""

# ruff: noqa: F811 - imported fixture

import hashlib
import json
import os
import sqlite3
import stat
from pathlib import Path

import pytest

from media_preview_generator.audio_jobs import inputs
from media_preview_generator.loudness import job
from media_preview_generator.web.jobs import RETRY_STATE_CONFIG_KEYS, JobManager, JobStatus
from tests.loudness.conftest import Lifecycle, lifecycle  # noqa: F401 - fixture


def _selection() -> list[str]:
    return [f"/media/TV/Show/Season 01/episode-{number}.mkv" for number in range(1001)]


def test_large_job_keeps_exact_selection_after_restart_and_small_progress_events(tmp_path, monkeypatch):
    manager = JobManager(config_dir=str(tmp_path))
    events = []
    monkeypatch.setattr(manager, "_emit_event", lambda name, data: events.append((name, json.dumps(data))))
    paths = _selection()
    created = manager.create_job(kind="loudness", config={"file_paths": paths, "server_id": "plex"})
    manager.set_publishers(created.id, [{"server_id": "plex", "counts": {job.UP_TO_DATE: 1}}])

    assert created.config["file_paths"] == []
    assert created.config["file_paths_count"] == len(paths)
    assert inputs.read_file_paths(tmp_path, created.config) == paths
    assert all(len(payload) < 4096 for _, payload in events)
    assert {name for name, _ in events} >= {"job_created", "job_updated"}

    reloaded = JobManager(config_dir=str(tmp_path))
    restored = reloaded.get_job(created.id)
    assert restored.config["server_id"] == "plex"
    assert inputs.read_file_paths(tmp_path, restored.config) == paths


def test_small_selection_keeps_legacy_inline_format(tmp_path):
    paths = _selection()[:500]
    manager = JobManager(config_dir=str(tmp_path))
    created = manager.create_job(kind="loudness", config={"file_paths": paths})
    assert created.config == {"file_paths": paths}
    assert inputs.read_file_paths(tmp_path, created.config) == paths
    assert not (tmp_path / "loudness_inputs").exists()


def test_large_retry_keeps_accounting_out_of_updates_and_out_of_reruns(tmp_path):
    manager = JobManager(config_dir=str(tmp_path))
    paths = _selection()
    baseline = {
        "outcome": {job.WAITING: len(paths)},
        "publishers": [],
        "files": {path: {"file": path, "outcome": job.WAITING, "servers": []} for path in paths},
    }
    created = manager.create_job(kind="loudness", config={"file_paths": paths, "retry_baseline": baseline})

    assert "retry_baseline" not in created.config
    assert created.config["retry_baseline_in_input"] is True
    assert len(json.dumps(created.to_dict())) < 4096
    expanded = inputs.load_file_input(tmp_path, created.config)
    assert expanded["file_paths"] == paths
    assert expanded["retry_baseline"] == baseline

    rerun = {key: value for key, value in created.config.items() if key not in RETRY_STATE_CONFIG_KEYS}
    assert inputs.read_file_paths(tmp_path, rerun) == paths
    assert "retry_baseline" not in inputs.load_file_input(tmp_path, rerun)


@pytest.mark.parametrize("removal", ["delete", "clear", "retention"])
def test_shared_input_survives_original_deletion_until_last_clone_is_removed(tmp_path, removal):
    manager = JobManager(config_dir=str(tmp_path))
    original = manager.create_job(kind="loudness", config={"file_paths": _selection()})
    clone = manager.create_job(kind="loudness", config=dict(original.config))
    stored = tmp_path / "loudness_inputs" / original.config["file_paths_ref"]
    assert len(list(stored.parent.iterdir())) == 1

    assert manager.delete_job(original.id)
    assert stored.is_file()
    assert inputs.read_file_paths(tmp_path, clone.config) == _selection()

    if removal == "delete":
        assert manager.delete_job(clone.id)
    elif removal == "clear":
        manager.complete_job(clone.id)
        assert manager.clear_completed_jobs() == 1
    else:
        manager.complete_job(clone.id)
        clone.completed_at = "2000-01-01T00:00:00+00:00"
        with manager._lock:
            manager._enforce_log_retention()
        assert manager.get_job(clone.id) is None
    assert not stored.exists()


def test_running_job_keeps_its_input(tmp_path):
    manager = JobManager(config_dir=str(tmp_path))
    created = manager.create_job(kind="loudness", config={"file_paths": _selection()})
    manager.start_job(created.id)
    assert not manager.delete_job(created.id)
    assert inputs.read_file_paths(tmp_path, created.config) == _selection()


def test_failed_durable_deletion_retains_input_for_record_on_disk(tmp_path, monkeypatch):
    manager = JobManager(config_dir=str(tmp_path))
    created = manager.create_job(kind="loudness", config={"file_paths": _selection()})
    clone = manager.create_job(kind="loudness", config=dict(created.config))
    delete = manager._storage.delete

    def fail_delete(job_id):
        if job_id == created.id:
            raise sqlite3.OperationalError("database is locked")
        delete(job_id)

    monkeypatch.setattr(manager._storage, "delete", fail_delete)
    manager.delete_job(created.id)
    manager.delete_job(clone.id)
    restored = JobManager(config_dir=str(tmp_path)).get_job(created.id)
    assert restored is not None
    assert inputs.read_file_paths(tmp_path, restored.config) == _selection()


@pytest.mark.parametrize(
    ("damage", "error", "message"),
    [
        ("missing", FileNotFoundError, "No such file"),
        ("changed", ValueError, "was changed on disk"),
        ("count", ValueError, "doesn't match the job"),
        ("reference", ValueError, "name this app didn't give it"),
        ("symlink", OSError, "symbolic links"),
    ],
)
def test_invalid_input_never_falls_back_to_all_libraries(tmp_path, damage, error, message):
    config = inputs.store_file_paths(tmp_path, {"file_paths": _selection()})
    stored = tmp_path / "loudness_inputs" / config["file_paths_ref"]
    if damage == "missing":
        stored.unlink()
    elif damage == "changed":
        # As many paths as the job says, so only the content hash can tell.
        stored.write_text(json.dumps({"version": 1, "paths": [f"/other{path}" for path in _selection()]}))
    elif damage == "count":
        config["file_paths_count"] -= 1
    elif damage == "reference":
        # A file that would read fine, reached by a path, so only the name check refuses it.
        (tmp_path / "settings.json").write_bytes(stored.read_bytes())
        config["file_paths_ref"] = "../settings.json"
    else:
        other = tmp_path / "other.json"
        stored.rename(other)
        stored.symlink_to(other)
    with pytest.raises(error, match=message):
        inputs.read_file_paths(tmp_path, config)


def test_a_job_that_saved_earlier_results_fails_when_its_input_has_none(tmp_path):
    config = inputs.store_file_paths(tmp_path, {"file_paths": _selection()})
    config["retry_baseline_in_input"] = True

    with pytest.raises(ValueError, match="saved results from earlier attempts"):
        inputs.load_file_input(tmp_path, config)


def test_a_folder_that_cant_be_synced_neither_fails_the_save_nor_leaves_a_temp_file(tmp_path, monkeypatch):
    real_fsync = os.fsync

    def fsync(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError("this filesystem doesn't sync folders")
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", fsync)

    config = inputs.store_file_paths(tmp_path, {"file_paths": _selection()})

    assert os.listdir(tmp_path / "loudness_inputs") == [config["file_paths_ref"]]
    assert inputs.read_file_paths(tmp_path, config) == _selection()


def _settings_beside_the_inputs(tmp_path) -> Path:
    """settings.json, with the inputs folder in place so a path through it resolves."""
    (tmp_path / "loudness_inputs").mkdir()
    settings = tmp_path / "settings.json"
    settings.write_text("{}")
    return settings


def test_deleting_a_job_never_removes_a_file_outside_the_inputs_folder(tmp_path):
    settings = _settings_beside_the_inputs(tmp_path)
    manager = JobManager(config_dir=str(tmp_path))
    created = manager.create_job(kind="loudness", config={"file_paths_ref": "../settings.json"})

    assert manager.delete_job(created.id)

    assert manager.get_job(created.id) is None
    assert settings.read_text() == "{}"


@pytest.mark.parametrize("reference", ["../settings.json", "settings.json", "a" * 64 + ".json/../../settings.json", ""])
def test_only_a_saved_inputs_own_name_can_be_deleted(tmp_path, reference):
    settings = _settings_beside_the_inputs(tmp_path)

    with pytest.raises(ValueError, match="saved file list"):
        inputs.delete_file_paths(tmp_path, reference)

    assert settings.exists()


@pytest.mark.parametrize("damage", ["changed", "count", "reference", "format", "retry-results"])
def test_a_damaged_input_names_the_jobs_file_list_not_one_feature(tmp_path, damage):
    """Loudness and voice activity jobs both save their list here, and the text is shown as the job's error."""
    config = inputs.store_file_paths(tmp_path, {"file_paths": _selection(), "retry_baseline": {"outcome": {}}})
    stored = tmp_path / "loudness_inputs" / config["file_paths_ref"]
    if damage == "changed":
        stored.write_text("{}")
    elif damage == "count":
        config["file_paths_count"] -= 1
    elif damage == "reference":
        config["file_paths_ref"] = "../settings.json"
    elif damage == "format":
        payload = b'{"version":2}'
        config["file_paths_ref"] = hashlib.sha256(payload).hexdigest() + ".json"
        (stored.parent / config["file_paths_ref"]).write_bytes(payload)

    with pytest.raises(ValueError, match="This job's saved (file list|results from earlier attempts)") as caught:
        inputs.load_file_input(tmp_path, config)

    assert "loudness" not in str(caught.value).lower()


def test_failed_input_write_creates_no_job_or_partial_selection(tmp_path, monkeypatch):
    manager = JobManager(config_dir=str(tmp_path))

    def fail_replace(_source, _destination):
        raise OSError("disk full")

    monkeypatch.setattr(inputs.os, "replace", fail_replace)
    with pytest.raises(OSError, match="disk full"):
        manager.create_job(kind="loudness", config={"file_paths": _selection()})
    assert manager.get_all_jobs() == []
    assert list((tmp_path / "loudness_inputs").iterdir()) == []


def test_manifest_runner_processes_only_selected_files(lifecycle: Lifecycle, monkeypatch):
    monkeypatch.setattr(inputs, "INLINE_FILE_LIMIT", 2)
    lifecycle.api_ready = True
    paths = [lifecycle.add_file(f"chosen-{number}.mkv") for number in range(3)]
    lifecycle.add_file("not-selected.mkv")
    created = lifecycle.start(paths)

    assert created.config["file_paths"] == []
    assert created.config["file_paths_count"] == 3
    assert created.status is JobStatus.COMPLETED
    assert {key: count for key, count in created.progress.outcome.items() if count} == {job.WRITTEN: 3}
    assert sorted(lifecycle.analyses) == [(path, 1) for path in paths]


def test_missing_manifest_fails_job_without_enumerating_other_libraries(lifecycle: Lifecycle, monkeypatch):
    monkeypatch.setattr(inputs, "INLINE_FILE_LIMIT", 2)
    paths = [lifecycle.add_file(f"chosen-{number}.mkv") for number in range(3)]
    created = job.create_loudness_job(library_name="Selected", priority=2, source="manual", file_paths=paths)
    stored = Path(lifecycle.manager.config_dir) / "loudness_inputs" / created.config["file_paths_ref"]
    stored.unlink()

    job.run_loudness_job(created.id)

    assert created.status is JobStatus.FAILED
    assert lifecycle.analyses == []
