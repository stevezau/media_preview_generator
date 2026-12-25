"""Chapter thumbnails redo only the ones an earlier version made, and only when a job asks."""

import json
from dataclasses import replace

import pytest

from media_preview_generator.processing import chapters, multi_server
from media_preview_generator.processing.multi_server import process_canonical_path
from media_preview_generator.results_versions.registry import CHAPTER_THUMBNAILS_VERSION
from tests.helpers.chapters import (
    PLEX_THUMB,
    chapter_config,
    chapter_plan,
    existing_bif,
    fake_extraction,
)
from tests.helpers.chapters import chapter_registry as _registry
from tests.helpers.chapters import prepare_for as _prepare_for
from tests.helpers.chapters import with_thumbs as _with_thumbs


@pytest.fixture
def config():
    return chapter_config()


@pytest.fixture
def plan(tmp_path):
    return chapter_plan(tmp_path)


@pytest.fixture
def extraction(monkeypatch):
    return fake_extraction(monkeypatch)


def _manifest(plan) -> dict:
    return json.loads(plan.manifest_path.read_text())


def _write_version(plan, version: int | None, **changes) -> None:
    manifest = _manifest(plan)
    manifest["profile"].pop("version", None)
    if version is not None:
        manifest["profile"]["version"] = version
    manifest["profile"].update(changes)
    plan.manifest_path.write_text(json.dumps(manifest))


@pytest.fixture
def made(plan, config, extraction):
    """A plan whose chapter images were made and registered by the current build."""
    chapters.publish_chapters(plan, config)
    images = chapters._fresh_images(plan)
    plan.target = replace(
        plan.target,
        chapters=tuple(
            replace(
                c, thumb_url=f"/library/media/2/chapterImages/{c.index}?mpgChapter={images[str(c.index)]['sha256']}"
            )
            for c in plan.target.chapters
        ),
    )
    return plan


def test_prepared_plan_carries_the_current_chapter_version(plan, config, monkeypatch):
    monkeypatch.setattr(chapters, "CHAPTER_THUMBNAILS_VERSION", 7)

    prepared = _prepare_for(plan, config, monkeypatch)

    assert prepared.profile["version"] == 7


def test_older_version_manifest_is_fresh_for_a_normal_run(made, monkeypatch):
    _write_version(made, 0)

    assert len(chapters._fresh_images(made)) == 2
    assert chapters.chapter_work_needed(made) is False


def test_changed_width_still_invalidates(made):
    _write_version(made, CHAPTER_THUMBNAILS_VERSION, width=640)

    assert chapters._fresh_images(made) == {}
    assert chapters.chapter_work_needed(made) is True


def test_chapters_older_and_redo_flag(made):
    assert chapters.chapters_older(made) is False
    assert chapters.chapter_work_needed(made, redo_older=True) is False

    _write_version(made, CHAPTER_THUMBNAILS_VERSION - 1)

    assert chapters.chapters_older(made) is True
    assert chapters.chapter_work_needed(made, redo_older=True) is True
    assert chapters.chapter_work_needed(made) is False


def test_manifest_without_a_version_counts_as_version_1(made, monkeypatch):
    monkeypatch.setattr(chapters, "CHAPTER_THUMBNAILS_VERSION", 2)
    made.profile["version"] = 2
    _write_version(made, None, width=made.profile["width"])

    assert chapters.chapters_older(made) is True


def test_plex_made_chapters_never_older(plan):
    _with_thumbs(plan, PLEX_THUMB.format(1), PLEX_THUMB.format(2))

    assert chapters.chapters_older(plan) is False


def test_no_manifest_is_not_older(plan):
    assert chapters.chapters_older(plan) is False


@pytest.mark.parametrize("flag", ["failed", "unsupported"])
def test_failed_manifest_is_not_redone(made, flag):
    manifest = _manifest(made)
    manifest["profile"]["version"] = CHAPTER_THUMBNAILS_VERSION - 1
    manifest[flag] = "decoder failed"
    made.manifest_path.write_text(json.dumps(manifest))

    assert chapters.chapters_older(made) is False


def _spy_publish(monkeypatch):
    real = chapters.publish_chapters
    seen = []

    def spy(plan, config, *, regenerate=False, **kwargs):
        seen.append(regenerate)
        return real(plan, config, regenerate=regenerate, **kwargs)

    monkeypatch.setattr(chapters, "publish_chapters", spy)
    return seen


def test_redo_regenerates_only_older_plans(made, mock_config, monkeypatch):
    registry = _registry(made)
    existing_bif(made, registry)
    monkeypatch.setattr(chapters, "prepare_chapters", lambda *_a, **_kw: made)
    seen = _spy_publish(monkeypatch)
    mock_config.redo_older = frozenset({"chapter_thumbnails"})

    process_canonical_path(made.canonical_path, registry, mock_config)
    assert seen == [False]  # current images: nothing redone
    seen.clear()

    _write_version(made, CHAPTER_THUMBNAILS_VERSION - 1)
    result = process_canonical_path(made.canonical_path, registry, mock_config)

    assert seen == [True]  # one publish, redoing the older images
    assert result.publishers[0].artifacts["chapters"]["updated"] is True
    assert _manifest(made)["profile"]["version"] == CHAPTER_THUMBNAILS_VERSION
    assert chapters.chapters_older(made) is False


def test_normal_job_leaves_older_chapters_alone(made, mock_config, monkeypatch):
    registry = _registry(made)
    existing_bif(made, registry)
    monkeypatch.setattr(chapters, "prepare_chapters", lambda *_a, **_kw: made)
    seen = _spy_publish(monkeypatch)
    mock_config.redo_older = frozenset()
    _write_version(made, CHAPTER_THUMBNAILS_VERSION - 1)

    result = process_canonical_path(made.canonical_path, registry, mock_config)

    assert seen == [False]
    assert result.status is multi_server.MultiServerStatus.SKIPPED
    assert result.publishers[0].artifacts["chapters"]["updated"] is False
    assert _manifest(made)["profile"]["version"] == CHAPTER_THUMBNAILS_VERSION - 1


def test_previews_scope_does_not_redo_chapters(made, mock_config, monkeypatch):
    registry = _registry(made)
    existing_bif(made, registry)
    monkeypatch.setattr(chapters, "prepare_chapters", lambda *_a, **_kw: made)
    seen = _spy_publish(monkeypatch)
    mock_config.redo_older = frozenset({"previews"})
    mock_config.redo_previews_since = None
    _write_version(made, CHAPTER_THUMBNAILS_VERSION - 1)

    result = process_canonical_path(made.canonical_path, registry, mock_config)

    assert seen == [False]
    assert result.status is multi_server.MultiServerStatus.SKIPPED
    assert result.publishers[0].artifacts["chapters"]["updated"] is False
    assert _manifest(made)["profile"]["version"] == CHAPTER_THUMBNAILS_VERSION - 1
