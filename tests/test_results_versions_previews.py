# ruff: noqa: F401, F811
"""Previews redo only the files an earlier version made, and only when a job asks (results versions, Task 3)."""

import json
import os
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from media_preview_generator.output import journal
from media_preview_generator.output.journal import PLEX_MTIME_SKEW_S, outputs_older, write_meta
from media_preview_generator.processing.multi_server import (
    MultiServerStatus,
    PublisherStatus,
    process_canonical_path,
)
from media_preview_generator.results_versions.registry import PREVIEWS_VERSION, redo_scope
from media_preview_generator.servers import Library, ServerRegistry, ServerType
from tests.test_processing_multi_server import (
    _populate_frames,
    _seed_canonical_file,
    _server_config,
    mock_config_for_processing,
)


def _sidecar_meta(output: Path) -> dict:
    return json.loads(output.with_suffix(output.suffix + ".meta").read_text())


def _set_meta_version(output: Path, version: int | None) -> None:
    meta_path = output.with_suffix(output.suffix + ".meta")
    data = json.loads(meta_path.read_text())
    data.pop("results_version", None)
    if version is not None:
        data["results_version"] = version
    meta_path.write_text(json.dumps(data))


def test_write_meta_records_results_version(tmp_path):
    media = _seed_canonical_file(tmp_path)
    output = tmp_path / "out.bif"
    output.write_bytes(b"bif")

    write_meta([output], str(media))

    meta = _sidecar_meta(output)
    assert meta["results_version"] == PREVIEWS_VERSION
    assert meta["schema"] == 1


def test_outputs_older_sidecar_without_field_is_version_1(tmp_path):
    media = _seed_canonical_file(tmp_path)
    output = tmp_path / "out.bif"
    output.write_bytes(b"bif")
    write_meta([output], str(media))
    _set_meta_version(output, None)

    assert outputs_older([output], content_addressed=False, since_epoch=None, current_version=2) is True
    assert outputs_older([output], content_addressed=False, since_epoch=None, current_version=1) is False


def test_outputs_older_sidecar_missing_counts_as_version_1(tmp_path):
    output = tmp_path / "out.bif"
    output.write_bytes(b"bif")

    assert outputs_older([output], content_addressed=False, since_epoch=None, current_version=2) is True


def test_outputs_older_plex_uses_mtime_and_skew(tmp_path):
    bundle = tmp_path / "index-sd.bif"
    bundle.write_bytes(b"bif")
    since = time.time()

    def aged(seconds_before_since: float) -> None:
        os.utime(bundle, (since - seconds_before_since, since - seconds_before_since))

    def older() -> bool:
        return outputs_older([bundle], content_addressed=True, since_epoch=since, current_version=2)

    aged(600)
    assert older() is True
    aged(60)
    assert older() is False
    aged(-60)
    assert older() is False
    aged(PLEX_MTIME_SKEW_S + 1)
    assert older() is True
    aged(600)
    assert outputs_older([bundle], content_addressed=True, since_epoch=None, current_version=2) is False


def test_redone_preview_is_not_older_again(tmp_path):
    media = _seed_canonical_file(tmp_path)
    output = tmp_path / "out.bif"
    output.write_bytes(b"bif")
    since = time.time() - 10

    write_meta([output], str(media))

    assert outputs_older([output], content_addressed=True, since_epoch=since, current_version=2) is False
    assert outputs_older([output], content_addressed=False, since_epoch=None, current_version=PREVIEWS_VERSION) is False


def test_redo_scope_keeps_known_keys_only():
    assert redo_scope(["previews", "bogus", "chapter_thumbnails", "previews"]) == ["previews", "chapter_thumbnails"]
    assert redo_scope("previews") == []
    assert redo_scope(None) == []


@pytest.fixture
def emby(tmp_path):
    media_dir = tmp_path / "data" / "movies"

    def make(name: str) -> Path:
        return _seed_canonical_file(media_dir, name=name)

    registry = ServerRegistry.from_settings(
        [
            _server_config(
                server_id="emby-1",
                server_type=ServerType.EMBY,
                libraries=[Library(id="1", name="Movies", remote_paths=(str(media_dir),), enabled=True)],
            )
        ]
    )
    return make, registry, media_dir


def _run(media: Path, registry, config, generate, **kwargs):
    with patch("media_preview_generator.processing.multi_server.generate_images", generate):
        return process_canonical_path(str(media), registry, config, **kwargs)


def _fake_generate(calls: list):
    def generate(video_file, output_folder, *args, **kwargs):
        calls.append(video_file)
        _populate_frames(output_folder, count=3)
        return (True, 3, "h264", 1.0, 30.0, None)

    return generate


def _seed_preview(media: Path, registry, config, version: int | None) -> Path:
    """Make the file's preview, then stamp it as made by ``version`` (None: a note without the field)."""
    _run(media, registry, config, _fake_generate([]))
    sidecar = next(media.parent.glob(f"{media.stem}-*.bif"))
    _set_meta_version(sidecar, version)
    return sidecar


@pytest.fixture
def newer_build(monkeypatch):
    """A build whose previews version is 2 (the registry's current is 1)."""
    monkeypatch.setattr("media_preview_generator.processing.multi_server.PREVIEWS_VERSION", 2)
    monkeypatch.setattr(journal, "PREVIEWS_VERSION", 2)


def test_normal_job_skips_older_previews(emby, mock_config_for_processing, newer_build):
    make, registry, _ = emby
    media = make("Old (2020).mkv")
    mock_config_for_processing.redo_older = frozenset()
    _seed_preview(media, registry, mock_config_for_processing, None)
    calls: list = []

    result = _run(media, registry, mock_config_for_processing, _fake_generate(calls))

    assert calls == []
    assert result.status is MultiServerStatus.SKIPPED


def test_redo_older_regenerates_only_older(emby, mock_config_for_processing, newer_build):
    make, registry, _ = emby
    old, current = make("Old (2020).mkv"), make("New (2024).mkv")
    mock_config_for_processing.redo_older = frozenset({"previews"})
    mock_config_for_processing.redo_previews_since = None
    _seed_preview(old, registry, mock_config_for_processing, None)
    _seed_preview(current, registry, mock_config_for_processing, 2)
    calls: list = []

    redone = _run(old, registry, mock_config_for_processing, _fake_generate(calls))
    kept = _run(current, registry, mock_config_for_processing, _fake_generate(calls))

    assert calls == [str(old)]
    assert redone.publishers[0].status is PublisherStatus.PUBLISHED
    assert kept.status is MultiServerStatus.SKIPPED


def test_redo_scope_excludes_other_features(emby, mock_config_for_processing, newer_build):
    make, registry, _ = emby
    media = make("Old (2020).mkv")
    mock_config_for_processing.redo_older = frozenset({"chapter_thumbnails"})
    _seed_preview(media, registry, mock_config_for_processing, None)
    calls: list = []

    result = _run(media, registry, mock_config_for_processing, _fake_generate(calls))

    assert calls == []
    assert result.status is MultiServerStatus.SKIPPED


def test_a_redo_leaves_the_preview_current(emby, mock_config_for_processing, newer_build):
    make, registry, _ = emby
    media = make("Old (2020).mkv")
    mock_config_for_processing.redo_older = frozenset({"previews"})
    mock_config_for_processing.redo_previews_since = None
    sidecar = _seed_preview(media, registry, mock_config_for_processing, None)
    calls: list = []

    _run(media, registry, mock_config_for_processing, _fake_generate(calls))
    again = _run(media, registry, mock_config_for_processing, _fake_generate(calls))

    assert len(calls) == 1
    assert again.status is MultiServerStatus.SKIPPED
    assert _sidecar_meta(sidecar)["results_version"] == 2


def test_forced_regenerate_unchanged(emby, mock_config_for_processing):
    make, registry, _ = emby
    media = make("Any (2020).mkv")
    mock_config_for_processing.redo_older = frozenset()
    _seed_preview(media, registry, mock_config_for_processing, PREVIEWS_VERSION)
    calls: list = []

    _run(media, registry, mock_config_for_processing, _fake_generate(calls), regenerate=True)

    assert calls == [str(media)]


def test_api_accepts_redo_older_and_drops_unknown(client, auth_headers):
    with patch("media_preview_generator.web.routes.api_jobs._start_job_async") as start:
        response = client.post(
            "/api/jobs",
            headers=auth_headers,
            json={"library_name": "All", "config": {"redo_older": ["previews", "bogus"]}},
        )

    assert response.status_code in (200, 201), response.get_data(as_text=True)
    assert response.get_json()["config"]["redo_older"] == ["previews"]
    assert start.call_args.args[1]["redo_older"] == ["previews"]


def test_manual_endpoint_accepts_redo_older(client, auth_headers, tmp_path):
    test_file = tmp_path / "movie.mkv"
    test_file.touch()

    with (
        patch("media_preview_generator.web.routes.api_jobs._start_job_async") as start,
        patch("media_preview_generator.web.routes.api_jobs.MEDIA_ROOT", str(tmp_path)),
    ):
        response = client.post(
            "/api/jobs/manual",
            headers=auth_headers,
            json={"file_paths": [str(test_file)], "redo_older": ["chapter_thumbnails", "bogus"]},
        )

    assert response.status_code == 201
    assert response.get_json()["config"]["redo_older"] == ["chapter_thumbnails"]
    assert start.call_args.args[1]["redo_older"] == ["chapter_thumbnails"]
