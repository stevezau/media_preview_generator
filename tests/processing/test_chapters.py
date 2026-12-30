"""Chapter artifact lifecycles, separate from an already completed BIF."""

import json
import os
import shutil
import time
import unicodedata
import xml.etree.ElementTree as ET
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from loguru import logger
from PIL import Image

from media_preview_generator.output.plex_bundle import PlexBundleAdapter
from media_preview_generator.output.plex_hash import calculate_plex_hash, get_source_fingerprint
from media_preview_generator.plex_db.errors import Capability
from media_preview_generator.processing import chapters, ffmpeg_runner, multi_server, preview_publish
from media_preview_generator.processing.ffmpeg_exits import CancellationError
from media_preview_generator.processing.media_details import MediaInfo
from media_preview_generator.processing.multi_server import process_canonical_path
from media_preview_generator.processing.publish_results import MultiServerStatus, PublisherStatus
from media_preview_generator.servers.base import Library
from media_preview_generator.servers.plex_chapters import ChapterError
from tests.conftest import CTIME_ONLY_CHANGES, change_ctime_only, change_source, write_chapter_image
from tests.helpers.chapters import PLEX_THUMB, _prepare_for, _registry, _with_thumbs, existing_bif


def test_partial_failure_keeps_success_and_retries_only_failed_chapter(
    chapter_plan, chapter_config, chapter_extraction
):
    run, register = chapter_extraction
    chapter_plan.folder.mkdir()
    old = chapter_plan.folder / "chapter2.jpg"
    write_chapter_image(old, "blue")
    old_bytes = old.read_bytes()

    def first(_source, start, output, *_args, **_kw):
        if start:
            raise RuntimeError("decoder failed")
        write_chapter_image(output)

    run.side_effect = first
    result = chapters.publish_chapters(chapter_plan, chapter_config)
    assert (result.status, result.completed, result.total) == ("failed", 1, 2)
    assert old.read_bytes() == old_bytes
    register.assert_not_called()
    assert set(chapters._fresh_images(chapter_plan)) == {"1"}
    run.reset_mock()
    run.side_effect = lambda _source, _start, path, *_args, **_kw: write_chapter_image(path, "green")
    result = chapters.publish_chapters(chapter_plan, chapter_config)
    assert (result.status, result.completed) == ("ready", 2)
    assert run.call_count == 1
    assert run.call_args.args[1] == 1000
    assert set(register.call_args.args[2]) == {1, 2}


def test_what_a_killed_run_left_in_the_chapters_folder_is_removed(
    chapter_plan, chapter_config, chapter_extraction, monkeypatch
):
    chapter_plan.folder.mkdir()
    frame_temp = chapter_plan.folder / ".mpg-chapter-ab12_xyz"
    frame_temp.mkdir()
    (frame_temp / "frame.jpg").write_bytes(b"partial")
    manifest_temp = chapter_plan.folder / ".mpg-chapters-cd34_uvw.json"
    manifest_temp.write_bytes(b"{")
    look_alikes = [".mpg-chapter-notes", ".mpg-chapters-cd34_uvw.json.bak", "chapter9.jpg"]
    for name in look_alikes:
        (chapter_plan.folder / name).write_bytes(b"keep")
    # An hour on: a folder's change time can't be set back from a test.
    later = SimpleNamespace(time=lambda: time.time() + 3700)
    monkeypatch.setattr("media_preview_generator.output.temp_files.time", later)

    chapters.publish_chapters(chapter_plan, chapter_config)

    assert not frame_temp.exists() and not manifest_temp.exists()
    assert all((chapter_plan.folder / name).exists() for name in look_alikes)


def test_registration_retry_reuses_images(chapter_plan, chapter_config, chapter_extraction):
    run, register = chapter_extraction
    register.side_effect = ChapterError("Plex unavailable", code="registration")
    outcome = chapters.publish_chapters(chapter_plan, chapter_config)
    assert outcome.status == "failed" and outcome.retryable
    assert run.call_count == 2
    run.reset_mock()
    register.side_effect = None
    assert chapters.publish_chapters(chapter_plan, chapter_config).status == "ready"
    run.assert_not_called()


def test_registered_fresh_images_need_no_work_but_cleared_refs_do(chapter_plan, chapter_config, chapter_extraction):
    run, register = chapter_extraction
    assert chapters.publish_chapters(chapter_plan, chapter_config).status == "ready"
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
    assert chapters.chapter_work_needed(chapter_plan, regenerate=True)
    run.reset_mock()
    register.reset_mock()
    assert chapters.publish_chapters(chapter_plan, chapter_config).status == "ready"
    run.assert_not_called()
    register.assert_not_called()
    chapter_plan.target = replace(
        chapter_plan.target, chapters=tuple(replace(c, thumb_url="") for c in chapter_plan.target.chapters)
    )
    assert chapters.chapter_work_needed(chapter_plan)
    assert chapters.publish_chapters(chapter_plan, chapter_config).status == "ready"
    run.assert_not_called()
    register.assert_called_once()


def test_chapter_images_plex_made_need_no_work_and_are_kept(chapter_plan, chapter_config, chapter_extraction):
    """Library Health counts Plex's own chapter images as done; a Previews job must agree (#436)."""
    run, register = chapter_extraction
    _with_thumbs(chapter_plan, PLEX_THUMB.format(1), PLEX_THUMB.format(2))

    assert chapters.chapter_work_needed(chapter_plan) is False
    outcome = chapters.publish_chapters(chapter_plan, chapter_config)

    assert (outcome.status, outcome.completed, outcome.total) == ("ready", 2, 2)
    assert outcome.message == "Plex's own chapter thumbnails kept"
    run.assert_not_called()
    register.assert_not_called()
    assert not chapter_plan.folder.exists()


def test_regenerate_replaces_plex_made_chapter_images(chapter_plan, chapter_config, chapter_extraction):
    run, register = chapter_extraction
    _with_thumbs(chapter_plan, PLEX_THUMB.format(1), PLEX_THUMB.format(2))

    assert chapters.chapter_work_needed(chapter_plan, regenerate=True) is True
    assert chapters.publish_chapters(chapter_plan, chapter_config, regenerate=True).status == "ready"

    assert run.call_count == 2
    assert set(register.call_args.args[2]) == {1, 2}


@pytest.mark.parametrize(
    "thumbs",
    [
        pytest.param(("PLEX1", ""), id="plex-image-missing-on-one-chapter"),
        pytest.param(("PLEX1", "/library/media/2/chapterImages/2?mpgChapter=stale"), id="mixed-with-an-app-image"),
    ],
)
def test_chapter_images_plex_made_only_in_part_are_still_filled(
    chapter_plan, chapter_config, chapter_extraction, thumbs
):
    """Only a full Plex-made set is left alone: Library Health counts a chapter without an image as to-do too."""
    run, register = chapter_extraction
    _with_thumbs(chapter_plan, *(PLEX_THUMB.format(1) if t == "PLEX1" else t for t in thumbs))

    assert chapters.chapter_work_needed(chapter_plan) is True
    assert chapters.publish_chapters(chapter_plan, chapter_config).status == "ready"

    assert run.call_count == 2
    register.assert_called_once()


def test_committed_refs_without_api_visibility_fail_verification_and_can_retry(
    chapter_plan, chapter_config, chapter_extraction
):
    run, register = chapter_extraction

    def committed_but_unverified(_server, _target, revisions, *, verify_source):
        verify_source()
        chapter_plan.target = replace(
            chapter_plan.target,
            chapters=tuple(
                replace(c, thumb_url=f"/library/media/2/chapterImages/{c.index}?mpgChapter={revisions[c.index]}")
                for c in chapter_plan.target.chapters
            ),
        )
        raise ChapterError("Plex API verification failed", code="registration")

    register.side_effect = committed_but_unverified
    outcome = chapters.publish_chapters(chapter_plan, chapter_config)
    assert outcome.status == "failed" and outcome.retryable
    run.reset_mock()
    assert chapters.chapter_work_needed(chapter_plan)
    outcome = chapters.publish_chapters(chapter_plan, chapter_config)
    assert outcome.status == "failed" and outcome.retryable
    run.assert_not_called()
    assert chapters.chapter_work_needed(chapter_plan)
    register.side_effect = None
    assert chapters.publish_chapters(chapter_plan, chapter_config).status == "ready"
    run.assert_not_called()
    assert not chapters.chapter_work_needed(chapter_plan)


def test_changed_chapter_timestamp_rebuilds_only_that_image(chapter_plan, chapter_config, chapter_extraction):
    run, _register = chapter_extraction
    chapters.publish_chapters(chapter_plan, chapter_config)
    run.reset_mock()
    chapter_plan.target = replace(
        chapter_plan.target,
        chapters=(chapter_plan.target.chapters[0], replace(chapter_plan.target.chapters[1], start_ms=1100)),
    )
    chapters.publish_chapters(chapter_plan, chapter_config)
    assert run.call_count == 1
    assert run.call_args.args[1] == 1100


def test_corrupt_image_does_not_invalidate_other_images(chapter_plan, chapter_config, chapter_extraction):
    run, _ = chapter_extraction
    chapters.publish_chapters(chapter_plan, chapter_config)
    (chapter_plan.folder / "chapter2.jpg").write_bytes(b"not an image")
    run.reset_mock()
    chapters.publish_chapters(chapter_plan, chapter_config)
    assert run.call_count == 1
    assert run.call_args.args[1] == 1000


def test_truncated_jpeg_with_valid_header_is_not_fresh(chapter_plan, chapter_config, chapter_extraction):
    run, _ = chapter_extraction
    chapters.publish_chapters(chapter_plan, chapter_config)
    path = chapter_plan.folder / "chapter2.jpg"
    data = path.read_bytes()
    path.write_bytes(data[:-100])
    with Image.open(path) as image:
        assert image.size == (1280, 720)
    assert "2" not in chapters._fresh_images(chapter_plan)
    with pytest.raises(OSError):
        chapters._revision(path)


def test_force_failure_does_not_leave_prior_manifest_fresh(chapter_plan, chapter_config, chapter_extraction):
    run, _ = chapter_extraction
    chapters.publish_chapters(chapter_plan, chapter_config)
    run.side_effect = RuntimeError("extraction failed")
    result = chapters.publish_chapters(chapter_plan, chapter_config, regenerate=True)
    assert result.status == "failed"
    assert result.completed == 0
    assert chapters._fresh_images(chapter_plan) == {}


def test_source_changed_during_extraction_never_replaces_image_or_registers(
    chapter_plan, chapter_config, chapter_extraction
):
    run, register = chapter_extraction

    def replace_source(_source, _start, output, *_args, **_kw):
        write_chapter_image(output)
        Path(chapter_plan.canonical_path).write_bytes(b"replacement source")

    run.side_effect = replace_source
    result = chapters.publish_chapters(chapter_plan, chapter_config)
    assert result.status == "failed" and result.retryable
    assert not (chapter_plan.folder / "chapter1.jpg").exists()
    register.assert_not_called()


def test_cancel_preserves_existing_outputs_and_stops_registration(chapter_plan, chapter_config, chapter_extraction):
    run, register = chapter_extraction
    chapters.publish_chapters(chapter_plan, chapter_config)
    before = {path.name: path.read_bytes() for path in chapter_plan.folder.iterdir()}
    chapter_plan.target = replace(
        chapter_plan.target,
        chapters=(chapter_plan.target.chapters[0], replace(chapter_plan.target.chapters[1], start_ms=1100)),
    )
    run.reset_mock()
    register.reset_mock()

    with pytest.raises(CancellationError):
        chapters.publish_chapters(chapter_plan, chapter_config, cancel_check=lambda: True)

    assert {path.name: path.read_bytes() for path in chapter_plan.folder.iterdir()} == before
    run.assert_not_called()
    register.assert_not_called()


def test_stale_plex_hash_waits_for_plex_without_image_work(chapter_plan, chapter_config, monkeypatch):
    server = chapter_plan.server
    server.path_mappings = []
    monkeypatch.setattr(
        "media_preview_generator.servers.plex_chapters.resolve_chapter_target",
        lambda *_a, **_k: replace(chapter_plan.target, bundle_hash="stale-hash"),
    )
    prepared = chapters.prepare_chapters(
        server,
        SimpleNamespace(output={"plex_config_folder": str(chapter_plan.folder.parent)}),
        chapter_plan.canonical_path,
        chapter_config,
    )
    assert prepared.target is None
    assert prepared.outcome.status == "waiting" and prepared.outcome.retryable
    assert "current source" in prepared.outcome.message
    assert not chapter_plan.folder.exists()


@pytest.mark.parametrize("size_delta, expected", [(0, "queued"), (1, "waiting")])
def test_bulk_scan_takes_plex_hash_on_size_match_without_reading_the_file(
    chapter_plan, chapter_config, monkeypatch, size_delta, expected
):
    chapter_plan.server.path_mappings = []
    server_hash = "f" + "0" * 39
    monkeypatch.setattr(
        "media_preview_generator.servers.plex_chapters.resolve_chapter_target",
        lambda *_a, **_k: replace(
            chapter_plan.target, bundle_hash=server_hash, source_size=chapter_plan.target.source_size + size_delta
        ),
    )
    monkeypatch.setattr(chapters, "calculate_plex_hash", MagicMock(side_effect=AssertionError("file was read")))
    plex_config = chapter_plan.folder.parent / "plex"
    prepared = chapters.prepare_chapters(
        chapter_plan.server,
        SimpleNamespace(output={"plex_config_folder": str(plex_config)}),
        chapter_plan.canonical_path,
        chapter_config,
        trust_server_hash=True,
    )
    assert prepared.outcome.status == expected
    if expected == "queued":
        bif = PlexBundleAdapter.bundle_bif_path(str(plex_config), server_hash)
        assert prepared.folder == bif.parent.parent / "Chapters"
    else:
        assert prepared.target is None


def test_timestamp_grab_ffmpeg_command(tmp_path, chapter_config, monkeypatch):
    """A chapter grab caps threads on the CPU, seeks before the input and writes one frame of the first video stream."""
    output = tmp_path / "frame.jpg"
    chapter_config.ffmpeg_path = "/usr/bin/ffmpeg"
    chapter_config.log_level = "INFO"
    commands = []

    def popen(args, **_kwargs):
        commands.append(list(args))
        write_chapter_image(output)
        process = MagicMock(returncode=0, pid=4242)
        process.poll.return_value = 0
        return process

    monkeypatch.setattr(ffmpeg_runner.subprocess, "Popen", popen)
    monkeypatch.setattr(ffmpeg_runner, "dies_with_caller", lambda args: (args, None))
    track = SimpleNamespace(hdr_format=None, transfer_characteristics=None, duration=60000)
    chapters.extract_chapter_frame(
        "movie.mkv", 1234, output, chapter_config, media_info=SimpleNamespace(video_tracks=[track])
    )

    assert commands == [
        [
            "/usr/bin/ffmpeg",
            "-loglevel",
            "info",
            "-threads",
            "2",
            "-filter_threads",
            "2",
            "-ss",
            "1.234",
            "-i",
            "movie.mkv",
            "-an",
            "-sn",
            "-dn",
            "-q:v",
            "4",
            "-vf",
            "null,setparams=color_trc=bt709,scale=w=1280:h=-2",
            "-map",
            "0:V:0",
            "-frames:v",
            "1",
            "-threads:v",
            "2",
            str(output),
        ]
    ]


@pytest.mark.parametrize("kind", ["sdr", "pq", "hlg"])
def test_timestamp_runner_uses_correct_color_path_and_bounded_threads(tmp_path, chapter_config, monkeypatch, kind):
    track = SimpleNamespace(
        hdr_format=None,
        transfer_characteristics={"pq": "PQ", "hlg": "HLG"}.get(kind),
    )
    output = tmp_path / "frame.jpg"
    runner = MagicMock(side_effect=lambda **_kw: (write_chapter_image(output), (0, 0.1, 1, []))[1])
    factory = MagicMock(return_value=runner)
    monkeypatch.setattr(chapters, "create_ffmpeg_runner", factory)
    chapters.extract_chapter_frame(
        "movie.mkv", 1234, output, chapter_config, media_info=SimpleNamespace(video_tracks=[track])
    )
    kwargs = factory.call_args.kwargs
    assert kwargs["frame_args"].start_ms == 1234
    assert kwargs["frame_args"].output == str(output)
    assert kwargs["ffmpeg_threads_override"] == 2
    assert kwargs["gpu"] is None
    expected_scale = "scale=w=1280:h=-2"
    if kind != "sdr":
        expected_scale = "scale=w='min(iw,1280)':h=-2"
        assert kwargs["hdr10_zscale_chain"].endswith(
            "zscale=t=bt709:m=bt709:r=tv,format=yuv420p,scale=w=1280:h=-2:in_range=tv:out_range=pc,format=yuvj420p"
        )
    assert kwargs["base_scale"] == expected_scale
    assert kwargs["path_kind"] == ("sdr" if kind == "sdr" else "hdr10_zscale")
    assert runner.call_args.kwargs == {"use_skip": False}


@pytest.mark.parametrize("failure", [RuntimeError("FFmpeg exit 234"), ValueError("Invalid JPEG"), OSError("No frame")])
def test_extraction_errors_fail_instead_of_waiting_for_plex(chapter_plan, chapter_config, chapter_extraction, failure):
    run, register = chapter_extraction
    run.side_effect = failure

    result = chapters.publish_chapters(chapter_plan, chapter_config)

    assert result.status == "failed"
    assert (result.completed, result.total) == (0, 2)
    assert result.message == str(failure)
    register.assert_not_called()


def test_a_file_whose_details_mediainfo_cant_read_gets_every_chapter_and_one_warning(
    chapter_plan, chapter_config, chapter_extraction, monkeypatch
):
    run, register = chapter_extraction
    # What pymediainfo raises for a tag MediaInfo writes into its XML as it is (U+FFFF in a title).
    parse = MagicMock(side_effect=ET.ParseError("not well-formed (invalid token): line 50, column 8"))
    monkeypatch.setattr(MediaInfo, "parse", parse)
    read = MagicMock(wraps=chapters.read_media_info)
    monkeypatch.setattr(chapters, "read_media_info", read)
    warnings: list[str] = []
    sink = logger.add(lambda m: warnings.append(m.record["message"]), level="WARNING")
    try:
        result = chapters.publish_chapters(chapter_plan, chapter_config)
    finally:
        logger.remove(sink)

    assert (result.status, result.completed, result.total) == ("ready", 2, 2)
    assert parse.call_count == 1
    assert [call.kwargs["media_info"].video_tracks[0].hdr_format for call in run.call_args_list] == [None, None]
    assert len(warnings) == 1 and chapter_plan.canonical_path in warnings[0], warnings
    register.assert_called_once()
    read.assert_called_once_with(chapter_plan.canonical_path, ffmpeg_path=chapter_config.ffmpeg_path)


def test_a_chapter_frame_of_a_file_whose_details_mediainfo_cant_read_is_extracted(video_mediainfo_cant_read, tmp_path):
    config = SimpleNamespace(
        ffmpeg_path=shutil.which("ffmpeg"), ffmpeg_threads=2, thumbnail_quality=4, tonemap_algorithm="hable",
        log_level="INFO",
    )  # fmt: skip
    output = tmp_path / "chapter.jpg"

    chapters.extract_chapter_frame(video_mediainfo_cant_read, 2000, output, config)

    with Image.open(output) as image:
        assert image.width == 1280


def test_rejected_image_reports_actual_dimensions(tmp_path):
    output = tmp_path / "frame.jpg"
    Image.new("RGB", (1278, 534)).save(output, "JPEG")

    with pytest.raises(ValueError, match="expected a 1280px JPEG; got JPEG 1278x534"):
        chapters._revision(output)


@pytest.mark.parametrize(
    "error, status, retryable",
    [
        (ChapterError("Plex has not indexed the source", code="pending_index"), "waiting", True),
        (ChapterError("Plex chapter snapshot changed", code="source_changed"), "failed", True),
        (ChapterError("API verification failed", code="registration"), "failed", True),
        (ChapterError("Unsupported source", code="unsupported"), "failed", False),
        (chapters.SourceFileChangedError("File changed"), "failed", True),
        (chapters.ProbeTimeoutError("Probe timed out"), "failed", True),
        (chapters.ProbeStalledError("Probe stalled"), "failed", True),
        (chapters.ProbeError("Unreadable source"), "failed", False),
        (chapters.RequestException("Connection failed"), "failed", True),
        (TimeoutError("Connection timed out"), "failed", True),
        (PermissionError("Read-only folder"), "failed", False),
        (FileNotFoundError("Missing source"), "failed", False),
        (RuntimeError("Decoder failed"), "failed", False),
        (ValueError("Wrong image dimensions"), "failed", False),
        (chapters.UnsupportedChapterFormatError("Unsupported Dolby Vision"), "skipped", False),
        (ChapterError("Split version", code="unsupported_source"), "skipped", False),
        (ChapterError("Other version", code="other_version"), "skipped", False),
    ],
)
def test_chapter_failure_and_retry_eligibility_are_independent(error, status, retryable):
    result = chapters.chapter_failure(error, completed=2, total=3)

    assert result.status == status
    assert result.retryable is retryable
    assert (result.completed, result.total) == (2, 3)
    assert str(error) in result.message
    assert result.to_dict()["retryable"] is retryable


@pytest.mark.parametrize("state", [None, *chapters.Capability])
def test_only_transient_publisher_capability_failures_can_retry(state):
    result = chapters.chapter_failure(chapters.PublishError("Registration unavailable", state=state))

    assert result.status == "failed"
    assert result.retryable is (
        state
        in {None, chapters.Capability.READY, chapters.Capability.UNREACHABLE, chapters.Capability.AGENT_UNAVAILABLE}
    )


def test_unwritable_chapter_folder_fails_with_actionable_reason(
    chapter_plan, chapter_config, chapter_extraction, monkeypatch
):
    mkdir = Path.mkdir

    def denied(path, *args, **kwargs):
        if path == chapter_plan.folder:
            raise PermissionError("Permission denied: Chapters")
        return mkdir(path, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", denied)

    result = chapters.publish_chapters(chapter_plan, chapter_config)

    assert result.status == "failed" and not result.retryable
    assert "Check the app user's access" in result.message
    chapter_extraction[0].assert_not_called()
    chapter_extraction[1].assert_not_called()


def test_dv_without_compatible_base_fails_without_starting_unselected_gpu(tmp_path, chapter_config, monkeypatch):
    track = SimpleNamespace(hdr_format="Dolby Vision", transfer_characteristics=None)
    factory = MagicMock()
    monkeypatch.setattr(chapters, "create_ffmpeg_runner", factory)
    with pytest.raises(chapters.UnsupportedChapterFormatError, match="Dolby Vision"):
        chapters.extract_chapter_frame(
            "movie.mkv", 0, tmp_path / "frame.jpg", chapter_config, media_info=SimpleNamespace(video_tracks=[track])
        )
    factory.assert_not_called()


def test_dv_record_on_an_sdr_curve_is_extracted_as_sdr(tmp_path, chapter_config, monkeypatch):
    track = SimpleNamespace(
        hdr_format="Dolby Vision",
        hdr_format_profile="dvhe.08",
        transfer_characteristics="BT.709",
        color_primaries="BT.709",
    )
    output = tmp_path / "frame.jpg"
    runner = MagicMock(side_effect=lambda **_kw: (write_chapter_image(output), (0, 0.1, 1, []))[1])
    factory = MagicMock(return_value=runner)
    monkeypatch.setattr(chapters, "create_ffmpeg_runner", factory)

    chapters.extract_chapter_frame(
        "movie.mkv", 1234, output, chapter_config, media_info=SimpleNamespace(video_tracks=[track])
    )

    kwargs = factory.call_args.kwargs
    assert kwargs["path_kind"] == "sdr"
    assert kwargs["base_scale"] == "scale=w=1280:h=-2"


def test_dv_profile5_tag_on_a_bt709_video_is_still_refused(tmp_path, chapter_config, monkeypatch):
    track = SimpleNamespace(hdr_format="Dolby Vision", hdr_format_profile="dvhe.05", transfer_characteristics="BT.709")
    factory = MagicMock()
    monkeypatch.setattr(chapters, "create_ffmpeg_runner", factory)
    with pytest.raises(chapters.UnsupportedChapterFormatError, match="Dolby Vision"):
        chapters.extract_chapter_frame(
            "movie.mkv", 0, tmp_path / "frame.jpg", chapter_config, media_info=SimpleNamespace(video_tracks=[track])
        )
    factory.assert_not_called()


def test_no_chapters_code_maps_to_none_outcome():
    result = chapters.chapter_failure(ChapterError("No chapters", code="no_chapters"), completed=2, total=3)

    assert result.status == "none"
    assert result.message == "No chapters"
    assert result.retryable is False


def test_no_video_stream_is_unsupported_source(tmp_path, chapter_config):
    with pytest.raises(chapters.UnsupportedChapterFormatError, match="No video stream"):
        chapters.extract_chapter_frame(
            "movie.mkv", 0, tmp_path / "frame.jpg", chapter_config, media_info=SimpleNamespace(video_tracks=[])
        )
    assert chapters.chapter_failure(chapters.UnsupportedChapterFormatError("No video stream")).status == "skipped"


@pytest.mark.parametrize("check_only", [False, True])
def test_existing_bif_chapter_backfill_does_not_extract_or_pack_bif(
    chapter_plan, mock_config, chapter_extraction, monkeypatch, check_only
):
    registry = _registry(chapter_plan)
    bif = existing_bif(chapter_plan, registry)
    monkeypatch.setattr(chapters, "prepare_chapters", lambda *_a, **_kw: chapter_plan)
    generate = MagicMock(side_effect=AssertionError("BIF extraction must not run"))
    pack = MagicMock(side_effect=AssertionError("BIF packing must not run"))
    monkeypatch.setattr("media_preview_generator.processing.preview_frames.generate_images", generate)
    monkeypatch.setattr("media_preview_generator.output.bif_writer.generate_bif", pack)
    progress = []
    previews = preview_publish.process_canonical_path_previews

    def check_scrubber_progress(*args, **kwargs):
        assert progress[-1] is None  # Clear chapter preparation before any scrubber work.
        return previews(*args, **kwargs)

    preview_boundary = MagicMock(side_effect=check_scrubber_progress)
    monkeypatch.setattr(multi_server, "process_canonical_path_previews", preview_boundary)
    result = process_canonical_path(
        chapter_plan.canonical_path,
        registry,
        mock_config,
        check_only=check_only,
        chapter_progress_callback=progress.append,
    )
    assert result.status is (MultiServerStatus.NEEDS_GENERATION if check_only else MultiServerStatus.PUBLISHED)
    assert bif.read_bytes() == b"existing BIF"
    generate.assert_not_called()
    pack.assert_not_called()
    preview_boundary.assert_called_once()
    if check_only:
        chapter_extraction[0].assert_not_called()
    else:
        assert chapter_extraction[0].call_count == 2
        assert result.publishers[0].artifacts["chapters"]["status"] == "ready"
        assert result.publishers[0].artifacts["chapters"]["updated"] is True
        assert result.publishers[0].artifacts["bif"]["status"] == "skipped_output_exists"
        # Counted as generated, so the file's reason says the scrubber was reused (#436).
        assert result.message == "Chapter thumbnails updated; previews already existed"
        assert progress[-1] == {"stage": "complete", "processed": 2, "total": 2, "ready": 2, "failed": 0}
    assert progress[0]["stage"] == "preparing"


def test_the_chapter_pass_keeps_the_cut_short_note_when_it_rewrites_the_message(
    chapter_plan, mock_config, chapter_extraction, monkeypatch
):
    registry = _registry(chapter_plan)
    existing_bif(chapter_plan, registry)
    monkeypatch.setattr(chapters, "prepare_chapters", lambda *_a, **_kw: chapter_plan)
    previews = preview_publish.process_canonical_path_previews

    def cut_short_previews(*args, **kwargs):
        result = previews(*args, **kwargs)
        result.cut_short_s = 632.1
        return result

    monkeypatch.setattr(multi_server, "process_canonical_path_previews", cut_short_previews)

    result = process_canonical_path(chapter_plan.canonical_path, registry, mock_config)

    assert result.message == (
        "Chapter thumbnails updated; previews already existed. "
        "The file looks cut short at 10:32; the preview covers only that part."
    )


def test_plex_made_chapter_images_beside_an_existing_bif_leave_the_file_untouched(
    chapter_plan, mock_config, chapter_extraction, monkeypatch
):
    """The #436 report: a full-library job sent these to a worker and counted them as generated."""
    _with_thumbs(chapter_plan, PLEX_THUMB.format(1), PLEX_THUMB.format(2))
    registry = _registry(chapter_plan)
    existing_bif(chapter_plan, registry)
    monkeypatch.setattr(chapters, "prepare_chapters", lambda *_a, **_kw: chapter_plan)

    checked = process_canonical_path(chapter_plan.canonical_path, registry, mock_config, check_only=True)
    assert checked.status is MultiServerStatus.SKIPPED

    result = process_canonical_path(chapter_plan.canonical_path, registry, mock_config)
    assert result.status is MultiServerStatus.SKIPPED
    assert result.publishers[0].artifacts["chapters"]["updated"] is False
    chapter_extraction[0].assert_not_called()
    chapter_extraction[1].assert_not_called()


def test_disabled_chapters_never_resolve_metadata(chapter_plan, mock_config, monkeypatch):
    registry = _registry(chapter_plan, enabled=False)
    prepare = MagicMock(side_effect=AssertionError("disabled chapter lookup"))
    monkeypatch.setattr(chapters, "prepare_chapters", prepare)
    process_canonical_path(chapter_plan.canonical_path, registry, mock_config, check_only=True)
    prepare.assert_not_called()


@pytest.mark.parametrize(("kinds", "wanted"), [(["photo"], False), (["photo", "movie"], True), (["movie"], True)])
def test_a_clip_only_in_photo_libraries_gets_no_chapter_work(chapter_plan, mock_config, monkeypatch, kinds, wanted):
    registry = _registry(chapter_plan)
    folder = str(Path(chapter_plan.canonical_path).parent)
    registry.get_config("plex").libraries[:] = [
        Library(id=str(number), name=kind, remote_paths=(folder,), enabled=True, kind=kind)
        for number, kind in enumerate(kinds)
    ]
    prepare = MagicMock(return_value=chapter_plan)
    monkeypatch.setattr(chapters, "prepare_chapters", prepare)

    process_canonical_path(chapter_plan.canonical_path, registry, mock_config, check_only=True)

    assert prepare.called is wanted


@pytest.mark.parametrize(
    "source, webhook_source, webhook_paths, trusted",
    [
        (None, None, None, True),
        ("sonarr", None, None, False),
        (None, "radarr", None, False),
        (None, None, ["/data/x.mkv"], False),
    ],
)
def test_only_bulk_scans_let_chapter_planning_trust_plex_hash(
    chapter_plan, mock_config, monkeypatch, source, webhook_source, webhook_paths, trusted
):
    registry = _registry(chapter_plan)
    mock_config.webhook_source = webhook_source
    mock_config.webhook_paths = webhook_paths
    prepare = MagicMock(return_value=chapter_plan)
    monkeypatch.setattr(chapters, "prepare_chapters", prepare)
    process_canonical_path(chapter_plan.canonical_path, registry, mock_config, check_only=True, source=source)
    assert prepare.call_args.kwargs["trust_server_hash"] is trusted


@pytest.mark.parametrize("already_registered", [False, True])
def test_chapter_update_provenance_distinguishes_registration_from_reused_outputs(
    chapter_plan, mock_config, chapter_config, chapter_extraction, monkeypatch, already_registered
):
    run, register = chapter_extraction
    registry = _registry(chapter_plan)
    existing_bif(chapter_plan, registry)
    assert chapters.publish_chapters(chapter_plan, chapter_config).status == "ready"
    images = chapters._fresh_images(chapter_plan)
    if already_registered:
        chapter_plan.target = replace(
            chapter_plan.target,
            chapters=tuple(
                replace(
                    c, thumb_url=f"/library/media/2/chapterImages/{c.index}?mpgChapter={images[str(c.index)]['sha256']}"
                )
                for c in chapter_plan.target.chapters
            ),
        )
    monkeypatch.setattr(chapters, "prepare_chapters", lambda *_a, **_kw: chapter_plan)
    run.reset_mock()
    register.reset_mock()

    result = process_canonical_path(chapter_plan.canonical_path, registry, mock_config)

    assert result.status is (MultiServerStatus.SKIPPED if already_registered else MultiServerStatus.PUBLISHED)
    artifact = result.publishers[0].artifacts["chapters"]
    assert artifact["status"] == "ready"
    assert artifact["updated"] is (not already_registered)
    run.assert_not_called()
    if already_registered:
        register.assert_not_called()
    else:
        verify_source = register.call_args.kwargs["verify_source"]
        assert callable(verify_source)
        verify_source()
        register.assert_called_once_with(
            chapter_plan.server,
            chapter_plan.target,
            {int(index): entry["sha256"] for index, entry in images.items()},
            verify_source=verify_source,
        )


def test_ffmpeg_failure_preserves_existing_bif_and_records_chapter_warning(
    chapter_plan, mock_config, monkeypatch, tmp_path
):
    from media_preview_generator.jobs.job_messages import chapter_completion_warning
    from media_preview_generator.jobs.orchestrator import (
        merge_chain_publishers_best_per_path,
        outcome_for_multi_server_status,
        publisher_rows_from_result,
    )
    from media_preview_generator.web.jobs import JobManager

    registry = _registry(chapter_plan)
    bif = existing_bif(chapter_plan, registry)
    monkeypatch.setattr(chapters, "prepare_chapters", lambda *_a, **_kw: chapter_plan)
    track = SimpleNamespace(hdr_format=None, transfer_characteristics=None)
    monkeypatch.setattr(MediaInfo, "parse", lambda _path: SimpleNamespace(video_tracks=[track]))
    runner = MagicMock(return_value=(234, 0.1, 0, ["File ended prematurely"]))
    factory = MagicMock(return_value=runner)
    monkeypatch.setattr(chapters, "create_ffmpeg_runner", factory)
    register = MagicMock()
    monkeypatch.setattr("media_preview_generator.servers.plex_chapters.register_chapters", register)

    result = process_canonical_path(chapter_plan.canonical_path, registry, mock_config)

    assert result.status is MultiServerStatus.SKIPPED
    assert bif.read_bytes() == b"existing BIF"
    assert [call.kwargs["frame_args"].start_ms for call in factory.call_args_list] == [0, 1000]
    assert all(call.kwargs["base_scale"] == "scale=w=1280:h=-2" for call in factory.call_args_list)
    assert all(call.kwargs == {"use_skip": False} for call in runner.call_args_list)
    register.assert_not_called()
    manager = JobManager(config_dir=str(tmp_path / "jobs"))
    job = manager.create_job(library_name="Chapters")
    manager.record_file_result(
        job.id,
        chapter_plan.canonical_path,
        outcome_for_multi_server_status(result.status).value,
        servers=publisher_rows_from_result(result, chapter_plan.canonical_path),
    )
    stored = manager.get_file_results(job.id)
    assert stored[0]["outcome"] == "skipped_bif_exists"
    outcome = stored[0]["servers"][0]["artifacts"]["chapters"]
    assert outcome["status"] == "failed"
    assert "FFmpeg exit 234" in outcome["message"]
    assert "chapter thumbnails failed for 1" in chapter_completion_warning(
        merge_chain_publishers_best_per_path(stored), include_pending=True
    )


def test_waiting_chapters_preserve_bif_success_and_request_retry(chapter_plan, mock_config, monkeypatch):
    registry = _registry(chapter_plan)
    existing_bif(chapter_plan, registry)
    chapter_plan.target = None
    chapter_plan.outcome = chapters.ChapterOutcome(
        "waiting", message="Plex has not indexed this source yet", retryable=True
    )
    monkeypatch.setattr(chapters, "prepare_chapters", lambda *_a, **_kw: chapter_plan)
    result = process_canonical_path(chapter_plan.canonical_path, registry, mock_config, check_only=True)
    publisher = result.publishers[0]
    assert publisher.status is PublisherStatus.PUBLISHED_PENDING_CHAPTERS
    assert publisher.artifacts["bif"]["status"] == "skipped_output_exists"
    assert publisher.artifacts["chapters"]["updated"] is False
    from media_preview_generator.processing.retry_queue import PENDING_PUBLISHER_STATUSES

    assert publisher.status.value in PENDING_PUBLISHER_STATUSES


def test_a_regenerate_retry_remakes_chapters_that_waited_and_keeps_the_preview(
    chapter_plan, mock_config, chapter_extraction, monkeypatch
):
    registry = _registry(chapter_plan)
    bif = existing_bif(chapter_plan, registry)
    before = bif.stat().st_mtime_ns
    _with_thumbs(chapter_plan, PLEX_THUMB, PLEX_THUMB)
    monkeypatch.setattr(chapters, "prepare_chapters", lambda *_a, **_kw: chapter_plan)
    mock_config.regenerate_thumbnails = True
    mock_config.retry_owed = {chapter_plan.canonical_path: {"plex": "published_pending_chapters"}}

    process_canonical_path(chapter_plan.canonical_path, registry, mock_config)

    assert chapter_extraction[0].call_count == len(chapter_plan.target.chapters)
    assert bif.stat().st_mtime_ns == before


@pytest.mark.parametrize("source_chapters, expected", [((), "none"), ((object(),), "waiting")])
def test_empty_plex_rows_require_positive_source_chapter_check(
    chapter_plan, chapter_config, monkeypatch, source_chapters, expected
):
    chapter_plan.server.path_mappings = []
    monkeypatch.setattr(
        "media_preview_generator.servers.plex_chapters.resolve_chapter_target",
        lambda *_a, **_kw: replace(chapter_plan.target, chapters=()),
    )
    probe = MagicMock(return_value=SimpleNamespace(chapters=source_chapters, duration_ms=2000))
    monkeypatch.setattr(chapters, "probe_media", probe)
    result = chapters.prepare_chapters(
        chapter_plan.server,
        SimpleNamespace(output={"plex_config_folder": str(chapter_plan.folder.parent)}),
        chapter_plan.canonical_path,
        chapter_config,
    )
    assert result.outcome.status == expected
    assert probe.call_args.kwargs["timeout_s"] == 5


def test_a_library_scan_trusts_plexs_empty_chapter_list_without_probing(chapter_plan, chapter_config, monkeypatch):
    chapter_plan.server.path_mappings = []
    monkeypatch.setattr(
        "media_preview_generator.servers.plex_chapters.resolve_chapter_target",
        lambda *_a, **_kw: replace(chapter_plan.target, chapters=(), analysed=True),
    )
    probe = MagicMock(return_value=SimpleNamespace(chapters=(object(),), duration_ms=2000))
    monkeypatch.setattr(chapters, "probe_media", probe)
    result = chapters.prepare_chapters(
        chapter_plan.server,
        SimpleNamespace(output={"plex_config_folder": str(chapter_plan.folder.parent)}),
        chapter_plan.canonical_path,
        chapter_config,
        trust_server_hash=True,
    )
    assert result.outcome.status == "none"
    assert result.outcome.message == "No chapters"
    probe.assert_not_called()


@pytest.mark.parametrize("analysed", [False, "agent_without_signal"])
def test_a_library_scan_probes_a_part_plex_scanned_but_not_analysed(
    chapter_plan, chapter_config, monkeypatch, analysed
):
    chapter_plan.server.path_mappings = []
    target = replace(chapter_plan.target, chapters=())
    if analysed is False:
        target = replace(target, analysed=False)
    else:
        from media_preview_generator.markers.publishers.plex_chapters import target_from_json, target_to_json

        wire = target_to_json(target)
        del wire["analysed"]
        target = target_from_json(wire)
    assert target.analysed is False
    monkeypatch.setattr(
        "media_preview_generator.servers.plex_chapters.resolve_chapter_target", lambda *_a, **_kw: target
    )
    probe = MagicMock(return_value=SimpleNamespace(chapters=(), duration_ms=2000))
    monkeypatch.setattr(chapters, "probe_media", probe)
    result = chapters.prepare_chapters(
        chapter_plan.server,
        SimpleNamespace(output={"plex_config_folder": str(chapter_plan.folder.parent)}),
        chapter_plan.canonical_path,
        chapter_config,
        trust_server_hash=True,
    )
    assert result.outcome.status == "none"
    probe.assert_called_once()


def test_a_library_scan_still_waits_when_plex_indexed_a_different_size(chapter_plan, chapter_config, monkeypatch):
    chapter_plan.server.path_mappings = []
    monkeypatch.setattr(
        "media_preview_generator.servers.plex_chapters.resolve_chapter_target",
        lambda *_a, **_kw: replace(chapter_plan.target, chapters=(), source_size=chapter_plan.target.source_size + 1),
    )
    probe = MagicMock()
    monkeypatch.setattr(chapters, "probe_media", probe)
    result = chapters.prepare_chapters(
        chapter_plan.server,
        SimpleNamespace(output={"plex_config_folder": str(chapter_plan.folder.parent)}),
        chapter_plan.canonical_path,
        chapter_config,
        trust_server_hash=True,
    )
    assert result.outcome.status == "waiting"
    probe.assert_not_called()


@pytest.mark.parametrize("form", ["NFC", "NFD"])
def test_a_mapped_file_is_looked_up_under_the_spelling_plex_stores(chapter_plan, chapter_config, monkeypatch, form):
    """A name with accents saved on a Mac is decomposed on disk and in Plex, and Plex's database matches it exactly."""
    stored = f"/data/{unicodedata.normalize(form, 'Café.mkv')}"
    source = Path(chapter_plan.canonical_path).with_name(Path(stored).name)
    source.write_bytes(Path(chapter_plan.canonical_path).read_bytes())
    chapter_plan.server.path_mappings = [{"remote_prefix": "/data", "local_prefix": str(source.parent)}]

    def resolve(_server, path, **_kw):
        if path != stored:
            raise ChapterError("Plex has not indexed this source yet", code="pending_index")
        return chapter_plan.target

    monkeypatch.setattr("media_preview_generator.servers.plex_chapters.resolve_chapter_target", resolve)
    result = chapters.prepare_chapters(
        chapter_plan.server,
        SimpleNamespace(output={"plex_config_folder": str(chapter_plan.folder.parent)}),
        str(source),
        chapter_config,
        trust_server_hash=True,
    )
    assert result.outcome.status == "queued"


@pytest.mark.parametrize("failure", ["timeout", "source_changed", "cancel"])
def test_empty_plex_rows_never_complete_after_probe_failure_or_source_race(
    chapter_plan, chapter_config, monkeypatch, failure
):
    from media_preview_generator.media.ffprobe import ProbeTimeoutError

    chapter_plan.server.path_mappings = []
    monkeypatch.setattr(
        "media_preview_generator.servers.plex_chapters.resolve_chapter_target",
        lambda *_a, **_kw: replace(chapter_plan.target, chapters=()),
    )
    cancelled = False

    def probe(*_a, **_kw):
        nonlocal cancelled
        if failure == "timeout":
            raise ProbeTimeoutError("metadata probe timed out")
        if failure == "source_changed":
            Path(chapter_plan.canonical_path).write_bytes(b"replacement source")
        if failure == "cancel":
            cancelled = True
        return SimpleNamespace(chapters=(), duration_ms=2000)

    monkeypatch.setattr(chapters, "probe_media", probe)

    def prepare():
        return chapters.prepare_chapters(
            chapter_plan.server,
            SimpleNamespace(output={"plex_config_folder": str(chapter_plan.folder.parent)}),
            chapter_plan.canonical_path,
            chapter_config,
            cancel_check=lambda: cancelled,
        )

    if failure == "cancel":
        with pytest.raises(CancellationError):
            prepare()
    else:
        result = prepare()
        assert result.target is None and result.outcome.status == "failed"
        assert result.outcome.retryable


@pytest.mark.parametrize("cached", [0, 1, 2])
def test_chapter_progress_counts_cached_images_and_reports_registration(
    chapter_plan, chapter_config, chapter_extraction, cached
):
    run, register = chapter_extraction
    if cached:
        assert chapters.publish_chapters(chapter_plan, chapter_config).status == "ready"
        if cached == 1:
            (chapter_plan.folder / "chapter2.jpg").unlink()
    run.reset_mock()
    register.reset_mock()
    progress = []
    during_registration = []
    register.side_effect = lambda *_a, **_kw: during_registration.append(progress[-1])

    result = chapters.publish_chapters(chapter_plan, chapter_config, chapter_progress_callback=progress.append)

    assert result.status == "ready"
    assert [call.args[1] for call in run.call_args_list] == [0, 1000][cached:]
    expected = {"stage": "registering", "processed": 2, "total": 2, "ready": 2, "failed": 0}
    assert during_registration == [expected]
    assert progress[-1] == {**expected, "stage": "complete"}
    if cached < 2:
        first_attempt = next(snapshot for snapshot in progress if snapshot["stage"] == "extracting")
        assert first_attempt == {"stage": "extracting", "processed": cached, "total": 2, "ready": cached, "failed": 0}
    assert [snapshot["processed"] for snapshot in progress] == sorted(snapshot["processed"] for snapshot in progress)


def test_failed_chapter_attempt_advances_work_progress_without_counting_as_ready(
    chapter_plan, chapter_config, chapter_extraction
):
    run, register = chapter_extraction

    def extract(_source, start, output, *_args, **_kwargs):
        if start == 0:
            raise RuntimeError("Cannot decode first chapter")
        write_chapter_image(output)

    run.side_effect = extract
    progress = []
    result = chapters.publish_chapters(chapter_plan, chapter_config, chapter_progress_callback=progress.append)

    assert result.status == "failed"
    assert progress[-1] == {"stage": "failed", "processed": 2, "total": 2, "ready": 1, "failed": 1}
    assert {"stage": "extracting", "processed": 1, "total": 2, "ready": 0, "failed": 1} in progress
    assert all(snapshot["stage"] != "complete" for snapshot in progress)
    register.assert_not_called()


def test_chapter_registration_failure_keeps_completed_image_progress(chapter_plan, chapter_config, chapter_extraction):
    _, register = chapter_extraction
    register.side_effect = ChapterError("Plex verification failed", code="registration")
    progress = []

    result = chapters.publish_chapters(chapter_plan, chapter_config, chapter_progress_callback=progress.append)

    assert result.status == "failed"
    assert progress[-2:] == [
        {"stage": "registering", "processed": 2, "total": 2, "ready": 2, "failed": 0},
        {"stage": "failed", "processed": 2, "total": 2, "ready": 2, "failed": 0},
    ]


def test_cancellation_never_reports_remaining_chapter_work_complete(chapter_plan, chapter_config, chapter_extraction):
    run, register = chapter_extraction
    progress = []
    with pytest.raises(CancellationError):
        chapters.publish_chapters(
            chapter_plan,
            chapter_config,
            chapter_progress_callback=progress.append,
            cancel_check=lambda: bool(progress and progress[-1]["processed"] == 1),
        )
    assert progress[-1] == {"stage": "extracting", "processed": 1, "total": 2, "ready": 1, "failed": 0}
    assert [call.args[1] for call in run.call_args_list] == [0]
    register.assert_not_called()


def test_waiting_for_chapter_lock_reports_no_attempts_and_can_cancel(
    chapter_plan, chapter_config, chapter_extraction, monkeypatch
):
    lock = MagicMock()
    lock.acquire.return_value = False
    monkeypatch.setattr(chapters, "_LOCKS", (lock,))
    progress = []
    with pytest.raises(CancellationError):
        chapters.publish_chapters(
            chapter_plan, chapter_config, chapter_progress_callback=progress.append, cancel_check=lambda: True
        )
    assert progress == [{"stage": "waiting", "processed": 0, "total": 2, "ready": 0, "failed": 0}]
    lock.acquire.assert_called_once_with(timeout=0.1)
    lock.release.assert_not_called()
    chapter_extraction[0].assert_not_called()


def _analyze(plan):
    """Give the target what Plex's Analyze reads from the file as it is now."""
    source = Path(plan.canonical_path)
    plan.target = replace(plan.target, bundle_hash=calculate_plex_hash(source), source_size=source.stat().st_size)


def _as_item(plan, item, media, part):
    """The plan for another Plex item holding the same file, showing its own copy of this app's registration."""
    images = chapters._fresh_images(plan)
    target = replace(
        plan.target,
        rating_key=item,
        media_id=media,
        part_id=part,
        chapters=tuple(
            replace(
                c,
                thumb_url=(
                    f"/library/media/{media}/chapterImages/{c.index}?mpgChapter={images[str(c.index)]['sha256']}"
                    if str(c.index) in images
                    else ""
                ),
            )
            for c in plan.target.chapters
        ),
    )
    return replace(plan, target=target)


@pytest.mark.parametrize("item_id", [None, 7], ids=["no-item", "item-named"])
def test_a_file_plex_lists_as_several_items_asks_the_caller_to_name_one(
    chapter_plan, chapter_config, monkeypatch, item_id
):
    """Only "several items" reaches the caller, which then names each item; every other Plex refusal is an outcome."""

    def read(*_args, item_id_hint=None, **_kwargs):
        if item_id_hint is None:
            raise ChapterError("Plex lists this file as more than one item", code="several_items")
        return chapter_plan.target

    _prepare_for(chapter_plan, chapter_config, monkeypatch)
    monkeypatch.setattr("media_preview_generator.servers.plex_chapters.resolve_chapter_target", read)
    plex_config = Path(chapter_plan.canonical_path).parent / "plex"

    def prepare():
        return chapters.prepare_chapters(
            chapter_plan.server,
            SimpleNamespace(output={"plex_config_folder": str(plex_config)}),
            chapter_plan.canonical_path,
            chapter_config,
            item_id_hint=item_id,
        )

    if item_id is None:
        with pytest.raises(ChapterError) as raised:
            prepare()
        assert raised.value.code == "several_items"
    else:
        assert prepare().target is chapter_plan.target


def test_unsupported_format_is_stamped_and_next_prepare_skips_all_work(
    chapter_plan, chapter_config, chapter_extraction, monkeypatch
):
    run, register = chapter_extraction
    run.side_effect = chapters.UnsupportedChapterFormatError("Chapter thumbnails do not yet support Dolby Vision")
    chapter_plan.folder = _prepare_for(chapter_plan, chapter_config, monkeypatch).folder

    first = chapters.publish_chapters(chapter_plan, chapter_config)

    assert first.status == "skipped"
    assert first.retryable is False
    register.assert_not_called()
    again = _prepare_for(chapter_plan, chapter_config, monkeypatch)
    assert again.target is None
    assert again.outcome.status == "skipped"
    assert "Dolby Vision" in again.outcome.message
    assert chapters.chapter_work_needed(again) is False


def test_unsupported_stamp_is_ignored_by_regenerate_and_by_a_changed_file(
    chapter_plan, chapter_config, chapter_extraction, monkeypatch
):
    run, _register = chapter_extraction
    run.side_effect = chapters.UnsupportedChapterFormatError("Unsupported Dolby Vision")
    chapter_plan.folder = _prepare_for(chapter_plan, chapter_config, monkeypatch).folder
    chapters.publish_chapters(chapter_plan, chapter_config)

    assert _prepare_for(chapter_plan, chapter_config, monkeypatch, regenerate=True).target is not None
    Path(chapter_plan.canonical_path).write_bytes(b"different, longer video bytes")
    _analyze(chapter_plan)
    assert _prepare_for(chapter_plan, chapter_config, monkeypatch).outcome.status == "queued"


def test_unsupported_format_reports_skipped_stage_without_counting_failures(
    chapter_plan, chapter_config, chapter_extraction
):
    run, _register = chapter_extraction
    run.side_effect = chapters.UnsupportedChapterFormatError("Unsupported Dolby Vision")
    events = []

    chapters.publish_chapters(chapter_plan, chapter_config, chapter_progress_callback=events.append)

    assert events[-1]["stage"] == "skipped"
    assert events[-1]["failed"] == 0


def _past_end_on_second_chapter(run):
    def extract(_source, start_ms, path, *_args, **_kw):
        if start_ms == 1000:
            raise chapters.ChapterPastEndError("Chapter timestamp 1000ms is outside the current video's duration")
        write_chapter_image(path)

    run.side_effect = extract


def test_past_end_chapter_gets_no_thumbnail_and_the_rest_register(chapter_plan, chapter_config, chapter_extraction):
    run, register = chapter_extraction
    _past_end_on_second_chapter(run)
    events = []

    result = chapters.publish_chapters(chapter_plan, chapter_config, chapter_progress_callback=events.append)

    assert result.status == "ready"
    assert "1 chapter starts after the video ends and has no thumbnail" in result.message
    assert events[-1]["failed"] == 0
    assert list(register.call_args.args[2]) == [1]
    manifest = json.loads(chapter_plan.manifest_path.read_text())
    assert manifest["images"]["2"] == {"start_ms": 1000, "end_ms": 2000, "past_end": True}
    assert "sha256" in manifest["images"]["1"]
    assert manifest["verified"]["images"].keys() == {"1"}


def test_second_publish_does_not_seek_a_past_end_chapter_again(chapter_plan, chapter_config, chapter_extraction):
    run, register = chapter_extraction
    _past_end_on_second_chapter(run)
    chapters.publish_chapters(chapter_plan, chapter_config)
    register_after_first = register.call_count
    run.reset_mock()
    chapter_plan.target = replace(
        chapter_plan.target,
        chapters=(
            replace(
                chapter_plan.target.chapters[0],
                thumb_url=f"/library/media/2/chapterImages/1?mpgChapter={_manifest_sha(chapter_plan, '1')}",
            ),
            chapter_plan.target.chapters[1],
        ),
    )

    assert chapters.chapter_work_needed(chapter_plan) is False
    result = chapters.publish_chapters(chapter_plan, chapter_config)

    assert result.status == "ready"
    run.assert_not_called()
    assert register.call_count == register_after_first


def _manifest_sha(plan, index):
    return json.loads(plan.manifest_path.read_text())["images"][index]["sha256"]


def test_every_chapter_past_end_still_fails(chapter_plan, chapter_config, chapter_extraction):
    run, register = chapter_extraction
    run.side_effect = chapters.ChapterPastEndError("Chapter timestamp is outside the current video's duration")

    result = chapters.publish_chapters(chapter_plan, chapter_config)

    assert result.status == "failed"
    assert "All 2 chapters start after the video ends" in result.message
    register.assert_not_called()


def test_single_past_end_chapter_message_is_singular(chapter_plan, chapter_config, chapter_extraction):
    run, register = chapter_extraction
    run.side_effect = chapters.ChapterPastEndError("Chapter timestamp is after the last video frame")
    chapter_plan = replace(chapter_plan, target=replace(chapter_plan.target, chapters=chapter_plan.target.chapters[:1]))

    result = chapters.publish_chapters(chapter_plan, chapter_config)

    assert result.status == "failed"
    assert result.message == (
        "The only chapter starts after the video ends; no frame exists for it. Check the source chapter metadata."
    )
    register.assert_not_called()


def test_all_past_end_fails_with_a_clear_message_on_every_scan(chapter_plan, chapter_config, chapter_extraction):
    run, register = chapter_extraction
    run.side_effect = chapters.ChapterPastEndError("Chapter timestamp is outside the current video's duration")
    first = chapters.publish_chapters(chapter_plan, chapter_config)
    run.reset_mock()

    second = chapters.publish_chapters(chapter_plan, chapter_config)

    assert first.status == second.status == "failed"
    assert second.message == first.message
    assert second.message.startswith("All 2 chapters start after the video ends")
    assert second.retryable is False
    run.assert_not_called()
    register.assert_not_called()


def test_past_end_chapter_removes_its_stale_image(chapter_plan, chapter_config, chapter_extraction):
    run, _register = chapter_extraction
    _past_end_on_second_chapter(run)
    chapter_plan.folder.mkdir(parents=True)
    stale = chapter_plan.folder / "chapter2.jpg"
    write_chapter_image(stale)

    chapters.publish_chapters(chapter_plan, chapter_config)

    assert not stale.exists()
    assert (chapter_plan.folder / "chapter1.jpg").exists()


def test_corrupt_index_with_past_end_chapter_is_ready_with_note(
    chapter_plan, chapter_config, chapter_extraction, monkeypatch
):
    run, register = chapter_extraction
    monkeypatch.setattr(chapters, "inspect_seek_index", lambda *a, **kw: "Invalid Cues")
    track = SimpleNamespace(duration=1500)
    monkeypatch.setattr(MediaInfo, "parse", lambda _path: SimpleNamespace(video_tracks=[track]))
    chapter_plan.target = replace(
        chapter_plan.target,
        chapters=(chapter_plan.target.chapters[0], replace(chapter_plan.target.chapters[1], start_ms=9000)),
    )
    recovered = []

    def recover(_plan, chapter, staged):
        recovered.append(chapter.index)
        write_chapter_image(staged)
        return {"timestamp_ms": 0}

    monkeypatch.setattr(chapters, "recover_bif_frame", recover)

    result = chapters.publish_chapters(chapter_plan, chapter_config)

    assert result.status == "ready"
    assert "starts after the video ends" in result.message
    assert recovered == [1]
    run.assert_not_called()
    assert list(register.call_args.args[2]) == [1]


def _flood(_source, start_ms, *_args, **_kw):
    raise chapters.ChapterDiagnosticFloodError(
        f"Chapter extraction at {start_ms}ms produced excessive diagnostic output"
    )


class TestRememberedChapterFailures:
    def test_diagnostic_flood_is_remembered_and_next_prepare_skips(
        self, chapter_plan, chapter_config, chapter_extraction, monkeypatch
    ):
        run, register = chapter_extraction
        run.side_effect = _flood
        monkeypatch.setattr(chapters, "recover_bif_frame", lambda *_a: None)
        chapter_plan.folder = _prepare_for(chapter_plan, chapter_config, monkeypatch).folder

        first = chapters.publish_chapters(chapter_plan, chapter_config)

        assert first.status == "failed"
        run.reset_mock()
        again = _prepare_for(chapter_plan, chapter_config, monkeypatch)
        assert again.target is None
        assert again.outcome.status == "skipped"
        assert "failed before (FFmpeg produced excessive diagnostic output)" in again.outcome.message
        assert "retried when the file is replaced" in again.outcome.message
        assert chapters.chapter_work_needed(again) is False
        run.assert_not_called()
        register.assert_not_called()

    def test_changed_file_is_retried(self, chapter_plan, chapter_config, chapter_extraction, monkeypatch):
        run, _register = chapter_extraction
        run.side_effect = _flood
        monkeypatch.setattr(chapters, "recover_bif_frame", lambda *_a: None)
        chapter_plan.folder = _prepare_for(chapter_plan, chapter_config, monkeypatch).folder
        chapters.publish_chapters(chapter_plan, chapter_config)

        Path(chapter_plan.canonical_path).write_bytes(b"different, longer video bytes")
        _analyze(chapter_plan)

        assert _prepare_for(chapter_plan, chapter_config, monkeypatch).outcome.status == "queued"

    def test_regenerate_overrides_and_clears_memory(
        self, chapter_plan, chapter_config, chapter_extraction, monkeypatch
    ):
        run, _register = chapter_extraction
        run.side_effect = _flood
        monkeypatch.setattr(chapters, "recover_bif_frame", lambda *_a: None)
        chapter_plan.folder = _prepare_for(chapter_plan, chapter_config, monkeypatch).folder
        chapters.publish_chapters(chapter_plan, chapter_config)

        forced = _prepare_for(chapter_plan, chapter_config, monkeypatch, regenerate=True)
        assert forced.target is not None
        run.side_effect = lambda _source, _start, path, *_a, **_kw: write_chapter_image(path)
        assert chapters.publish_chapters(forced, chapter_config, regenerate=True).status == "ready"
        assert _prepare_for(chapter_plan, chapter_config, monkeypatch).outcome.status == "queued"

    @pytest.mark.parametrize(
        "error",
        [
            chapters.ChapterExtractionStalledError("watchdog stopped it"),
            TimeoutError("slow disk"),
            RuntimeError("Chapter extraction failed at 0ms (FFmpeg exit -9)"),
            ChapterError("Waiting for Plex Analyze", code="pending_index"),
        ],
    )
    def test_transient_failures_are_not_remembered(
        self, chapter_plan, chapter_config, chapter_extraction, monkeypatch, error
    ):
        run, _register = chapter_extraction
        run.side_effect = error
        monkeypatch.setattr(chapters, "recover_bif_frame", lambda *_a: None)
        chapter_plan.folder = _prepare_for(chapter_plan, chapter_config, monkeypatch).folder

        chapters.publish_chapters(chapter_plan, chapter_config)

        assert _prepare_for(chapter_plan, chapter_config, monkeypatch).outcome.status == "queued"

    @pytest.mark.parametrize("rc", [1, -9], ids=["exit-code", "signal"])
    def test_any_ffmpeg_exit_raises_plain_runtime_error_and_is_not_remembered(
        self, tmp_path, chapter_config, monkeypatch, rc
    ):
        track = SimpleNamespace(hdr_format=None, transfer_characteristics=None)
        runner = MagicMock(return_value=(rc, 0.1, 1, []))
        monkeypatch.setattr(chapters, "create_ffmpeg_runner", MagicMock(return_value=runner))

        with pytest.raises(RuntimeError, match=f"FFmpeg exit {rc}") as raised:
            chapters.extract_chapter_frame(
                "movie.mkv", 0, tmp_path / "frame.jpg", chapter_config, media_info=SimpleNamespace(video_tracks=[track])
            )

        assert type(raised.value) is RuntimeError
        assert chapters._repeatable_reason(raised.value) is None


def _unstamp(plan):
    """Remove the size, time and inode stamps from the manifest; returns what it then holds."""
    manifest = json.loads(plan.manifest_path.read_text())
    for entry in manifest["images"].values():
        for key in ("size", "mtime_ns", "ino"):
            entry.pop(key)
    plan.manifest_path.write_text(json.dumps(manifest))
    return manifest


class TestImageStamps:
    """An image whose size, modification time and inode match its stamp isn't read again to be hashed."""

    def _hashes(self, monkeypatch):
        hashed: list[str] = []
        real = chapters._file_sha256
        monkeypatch.setattr(chapters, "_file_sha256", lambda path: hashed.append(path.name) or real(path))
        return hashed

    def test_a_stamped_image_is_not_read_again(self, chapter_plan, chapter_config, chapter_extraction, monkeypatch):
        chapters.publish_chapters(chapter_plan, chapter_config)
        hashed = self._hashes(monkeypatch)
        assert set(chapters._fresh_images(chapter_plan)) == {"1", "2"}
        assert hashed == []

    def test_a_rewritten_image_is_hashed_and_a_different_one_is_not_fresh(
        self, chapter_plan, chapter_config, chapter_extraction, monkeypatch
    ):
        chapters.publish_chapters(chapter_plan, chapter_config)
        write_chapter_image(chapter_plan.folder / "chapter2.jpg", color="blue")
        hashed = self._hashes(monkeypatch)
        assert set(chapters._fresh_images(chapter_plan)) == {"1"}
        assert hashed == ["chapter2.jpg"]

    def test_an_unstamped_manifest_is_hashed_once_then_stamped(
        self, chapter_plan, chapter_config, chapter_extraction, monkeypatch
    ):
        chapters.publish_chapters(chapter_plan, chapter_config)
        manifest = _unstamp(chapter_plan)
        hashed = self._hashes(monkeypatch)

        assert set(chapters._fresh_images(chapter_plan)) == {"1", "2"}
        assert sorted(hashed) == ["chapter1.jpg", "chapter2.jpg"]
        stamped = json.loads(chapter_plan.manifest_path.read_text())
        assert stamped["verified"] == manifest["verified"]
        assert {k: v["sha256"] for k, v in stamped["images"].items()} == {
            k: v["sha256"] for k, v in manifest["images"].items()
        }

        hashed.clear()
        assert set(chapters._fresh_images(chapter_plan)) == {"1", "2"}
        assert hashed == []

    def test_a_same_size_rewrite_with_the_old_time_is_still_caught_by_its_new_inode(
        self, chapter_plan, chapter_config, chapter_extraction, monkeypatch
    ):
        chapters.publish_chapters(chapter_plan, chapter_config)
        path = chapter_plan.folder / "chapter2.jpg"
        before = os.stat(path)
        replacement = chapter_plan.folder / "replacement.jpg"
        replacement.write_bytes(bytes(reversed(path.read_bytes())))
        os.replace(replacement, path)
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        assert os.stat(path).st_size == before.st_size and os.stat(path).st_mtime_ns == before.st_mtime_ns
        assert "2" not in chapters._fresh_images(chapter_plan)

    def test_no_stamps_are_written_while_a_worker_holds_the_folder(
        self, chapter_plan, chapter_config, chapter_extraction
    ):
        chapters.publish_chapters(chapter_plan, chapter_config)
        before = _unstamp(chapter_plan)
        lock = chapters._folder_lock(chapter_plan)
        with lock:
            assert set(chapters._fresh_images(chapter_plan)) == {"1", "2"}
        assert json.loads(chapter_plan.manifest_path.read_text()) == before

    def test_a_manifest_a_worker_rewrote_meanwhile_keeps_its_entries(
        self, chapter_plan, chapter_config, chapter_extraction, monkeypatch
    ):
        chapters.publish_chapters(chapter_plan, chapter_config)
        _unstamp(chapter_plan)
        real = chapters._stamp_manifest

        def worker_first(plan_, proven):
            # A worker replaced chapter 2's entry (new hash) and wrote "failed" between the hash and the stamp.
            manifest = json.loads(plan_.manifest_path.read_text())
            manifest["images"]["2"]["sha256"] = "worker-wrote-this"
            manifest["failed"] = "worker state"
            plan_.manifest_path.write_text(json.dumps(manifest))
            real(plan_, proven)

        monkeypatch.setattr(chapters, "_stamp_manifest", worker_first)
        chapters._fresh_images(chapter_plan)
        after = json.loads(chapter_plan.manifest_path.read_text())
        assert after["failed"] == "worker state"
        assert after["images"]["2"]["sha256"] == "worker-wrote-this" and "ino" not in after["images"]["2"]
        assert "ino" in after["images"]["1"]


class TestOneFileSeveralPlexItems:
    """A double episode is two Plex items over one file: one bundle, one manifest, a registration per item."""

    def test_each_item_is_registered_once_and_neither_is_redone_by_later_scans(
        self, chapter_plan, chapter_config, chapter_extraction
    ):
        run, register = chapter_extraction
        assert chapters.publish_chapters(chapter_plan, chapter_config).status == "ready"
        first, second = _as_item(chapter_plan, 1, 2, 3), _as_item(chapter_plan, 7, 8, 9)
        assert not chapters.chapter_work_needed(first)
        assert chapters.chapter_work_needed(second)  # its own registration isn't proven yet
        register.reset_mock()
        assert chapters.publish_chapters(second, chapter_config).status == "ready"
        register.assert_called_once()
        assert register.call_args.args[1] is second.target
        assert register.call_args.args[2] == {
            int(index): entry["sha256"] for index, entry in chapters._fresh_images(second).items()
        }
        # Scans reach either item, in either order: neither needs work again, nothing registers again.
        register.reset_mock()
        for _ in range(2):
            for item_plan in (first, second):
                assert not chapters.chapter_work_needed(item_plan)
                assert chapters.publish_chapters(item_plan, chapter_config).status == "ready"
        register.assert_not_called()
        run.assert_called()  # only the first publish extracted
        assert run.call_count == 2

    def test_a_regeneration_drops_the_other_items_proof(self, chapter_plan, chapter_config, chapter_extraction):
        run, register = chapter_extraction
        chapters.publish_chapters(chapter_plan, chapter_config)
        second = _as_item(chapter_plan, 7, 8, 9)
        chapters.publish_chapters(second, chapter_config)
        manifest = json.loads(chapter_plan.manifest_path.read_text())
        assert [v["item"] for v in manifest["also_verified"]] == [1]
        write_chapter_image(
            chapter_plan.folder / "chapter1.jpg", color="blue"
        )  # the image changed: no registration of it is proven
        assert chapters.chapter_work_needed(_as_item(chapter_plan, 1, 2, 3))
        register.reset_mock()
        chapters.publish_chapters(chapter_plan, chapter_config, regenerate=True)
        manifest = json.loads(chapter_plan.manifest_path.read_text())
        assert manifest["verified"]["item"] == 1
        assert "also_verified" not in manifest
        assert chapters.chapter_work_needed(_as_item(chapter_plan, 7, 8, 9))

    def test_another_servers_or_another_images_proof_is_not_kept(
        self, chapter_plan, chapter_config, chapter_extraction
    ):
        chapters.publish_chapters(chapter_plan, chapter_config)
        manifest = json.loads(chapter_plan.manifest_path.read_text())
        foreign = {**manifest["verified"], "item": 50, "machine": "other-plex"}
        stale = {**manifest["verified"], "item": 60, "images": {"1": "0" * 64}}
        chapter_plan.manifest_path.write_text(json.dumps({**manifest, "also_verified": [foreign, stale]}))
        chapters.publish_chapters(_as_item(chapter_plan, 7, 8, 9), chapter_config)
        manifest = json.loads(chapter_plan.manifest_path.read_text())
        assert [v["item"] for v in manifest["also_verified"]] == [1]

    def test_a_changed_image_reextracted_drops_the_other_items_proof(
        self, chapter_plan, chapter_config, chapter_extraction
    ):
        run, register = chapter_extraction
        chapters.publish_chapters(chapter_plan, chapter_config)
        chapters.publish_chapters(_as_item(chapter_plan, 7, 8, 9), chapter_config)
        (chapter_plan.folder / "chapter1.jpg").unlink()  # gone: the next publish extracts it again, a new image
        run.side_effect = lambda _source, _start, path, *_args, **_kw: write_chapter_image(path, "green")
        chapters.publish_chapters(chapter_plan, chapter_config)
        manifest = json.loads(chapter_plan.manifest_path.read_text())
        assert manifest["verified"]["item"] == 1
        assert "also_verified" not in manifest
        assert chapters.chapter_work_needed(_as_item(chapter_plan, 7, 8, 9))

    def test_the_same_items_older_proof_is_never_kept_beside_its_new_one(
        self, chapter_plan, chapter_config, chapter_extraction
    ):
        """Plex re-adding an item gives it new media and part ids: its old proof must go, not pile up."""
        chapters.publish_chapters(chapter_plan, chapter_config)
        chapters.publish_chapters(_as_item(chapter_plan, 7, 8, 9), chapter_config)
        chapters.publish_chapters(_as_item(chapter_plan, 1, 20, 30), chapter_config)
        manifest = json.loads(chapter_plan.manifest_path.read_text())
        assert (manifest["verified"]["item"], manifest["verified"]["media"]) == (1, 20)
        assert [(v["item"], v["media"]) for v in manifest["also_verified"]] == [(7, 8)]


class TestEveryPlexItemOfAFile:
    """A job that names no Plex item, for a file Plex lists as several items, handles each item (#420)."""

    @pytest.fixture
    def two_items(self, chapter_plan, chapter_config, chapter_extraction, monkeypatch):
        """Items 1 and 7 share the file; both registered, then Plex's Analyze of item 1 wiped its references."""
        chapters.publish_chapters(chapter_plan, chapter_config)
        second = _as_item(chapter_plan, 7, 8, 9)
        chapters.publish_chapters(second, chapter_config)
        wiped = replace(
            chapter_plan.target, chapters=tuple(replace(c, thumb_url="") for c in chapter_plan.target.chapters)
        )
        by_item = {1: replace(chapter_plan, target=wiped), 7: second}
        prepared = []

        def prepare(server, *_args, item_id_hint=None, **_kwargs):
            prepared.append(item_id_hint)
            if item_id_hint is None:
                if None in by_item:  # one read as a single item, before Plex lists the rest
                    return replace(by_item.pop(None), server=server)
                raise ChapterError("Plex lists this file as more than one item", code="several_items")
            return replace(by_item[item_id_hint], server=server)

        monkeypatch.setattr(chapters, "prepare_chapters", prepare)
        registry = _registry(chapter_plan)
        existing_bif(chapter_plan, registry)
        holding = MagicMock(return_value=[1, 7])
        monkeypatch.setattr("media_preview_generator.servers.plex.PlexServer.items_holding_file", holding)
        chapter_extraction[0].reset_mock()
        chapter_extraction[1].reset_mock()
        return registry, prepared, holding, by_item

    def test_a_job_naming_no_item_restores_the_wiped_item(
        self, chapter_plan, mock_config, chapter_extraction, two_items
    ):
        registry, prepared, holding, _by_item = two_items
        run, register = chapter_extraction

        result = process_canonical_path(chapter_plan.canonical_path, registry, mock_config)

        assert {call.args for call in holding.call_args_list} == {(chapter_plan.canonical_path,)}
        assert prepared == [None, 1, 7, 1, 7]  # planned, then each read again after Plex's Analyze
        run.assert_not_called()  # the images are shared and still current
        register.assert_called_once()
        assert register.call_args.args[1].rating_key == 1
        assert result.publishers[0].artifacts["chapters"]["status"] == "ready"
        assert result.publishers[0].artifacts["chapters"]["updated"] is True

    def test_a_file_that_becomes_several_items_after_planning_restores_each(
        self, chapter_plan, mock_config, chapter_extraction, two_items
    ):
        """A new double episode: planned while Plex had one item, read again after Analyze as two."""
        registry, prepared, holding, by_item = two_items
        _run, register = chapter_extraction
        by_item[None] = replace(by_item[1], target=None, outcome=chapters.ChapterOutcome("waiting", retryable=True))

        result = process_canonical_path(chapter_plan.canonical_path, registry, mock_config)

        assert prepared == [None, None, 1, 7]
        register.assert_called_once()
        assert register.call_args.args[1].rating_key == 1
        assert result.publishers[0].artifacts["chapters"]["status"] == "ready"

    def test_a_regeneration_extracts_the_shared_images_once(
        self, chapter_plan, mock_config, chapter_extraction, two_items, monkeypatch
    ):
        registry, _prepared, _holding, _by_item = two_items
        run, register = chapter_extraction
        previews = preview_publish.process_canonical_path_previews
        monkeypatch.setattr(  # the scrubber BIF is kept: only the chapter half is under test
            multi_server,
            "process_canonical_path_previews",
            lambda *args, **kwargs: previews(*args, **{**kwargs, "regenerate": False}),
        )

        process_canonical_path(chapter_plan.canonical_path, registry, mock_config, regenerate=True)

        assert run.call_count == len(chapter_plan.target.chapters)
        assert sorted(call.args[1].rating_key for call in register.call_args_list) == [1, 7]

    def test_a_regeneration_skips_past_an_item_without_chapters(
        self, chapter_plan, mock_config, chapter_extraction, two_items, monkeypatch
    ):
        registry, _prepared, _holding, by_item = two_items
        run, _register = chapter_extraction
        by_item[1] = replace(
            by_item[1], target=None, outcome=chapters.ChapterOutcome("skipped", message="Other version")
        )
        previews = preview_publish.process_canonical_path_previews
        monkeypatch.setattr(
            multi_server,
            "process_canonical_path_previews",
            lambda *args, **kwargs: previews(*args, **{**kwargs, "regenerate": False}),
        )

        process_canonical_path(chapter_plan.canonical_path, registry, mock_config, regenerate=True)

        assert run.call_count == len(chapter_plan.target.chapters)  # item 7 still re-extracts them

    def test_a_job_naming_its_item_handles_only_that_item(
        self, chapter_plan, mock_config, chapter_extraction, two_items
    ):
        registry, prepared, holding, _by_item = two_items
        _run, register = chapter_extraction

        process_canonical_path(chapter_plan.canonical_path, registry, mock_config, item_id_by_server={"plex": "7"})

        holding.assert_not_called()
        assert prepared == [7, 7]
        register.assert_not_called()  # item 7 is still registered

    def test_a_retryable_item_keeps_the_file_retrying(self, chapter_plan, mock_config, chapter_extraction, two_items):
        registry, _prepared, _holding, by_item = two_items
        _run, register = chapter_extraction
        by_item[7] = replace(
            by_item[7],
            target=replace(
                by_item[7].target, chapters=tuple(replace(c, thumb_url="") for c in by_item[7].target.chapters)
            ),
        )

        def refuse(_server, target, *_args, **_kwargs):
            if target.rating_key == 1:
                raise ChapterError("Plex metadata is unsupported", code="unsupported")
            raise ChapterError("Plex is busy", state=Capability.UNREACHABLE)

        register.side_effect = refuse

        result = process_canonical_path(chapter_plan.canonical_path, registry, mock_config)

        chapters_artifact = result.publishers[0].artifacts["chapters"]
        assert (chapters_artifact["status"], chapters_artifact["retryable"]) == ("failed", True)
        assert result.publishers[0].status is PublisherStatus.PUBLISHED_CHAPTERS_FAILED

    def test_plex_not_listing_the_items_keeps_the_old_skip(
        self, chapter_plan, mock_config, chapter_extraction, two_items
    ):
        registry, prepared, holding, _by_item = two_items
        holding.return_value = []

        result = process_canonical_path(chapter_plan.canonical_path, registry, mock_config)

        assert prepared == [None]
        assert result.publishers[0].artifacts["chapters"]["status"] == "skipped"
        chapter_extraction[1].assert_not_called()


class TestIdenticalCopies:
    """Identical copies at two paths share Plex's chapter folder; their own modified times must not matter."""

    def test_copies_with_different_modified_times_settle(
        self, chapter_plan, chapter_config, chapter_extraction, tmp_path
    ):
        run, register = chapter_extraction
        copy = tmp_path / "copy.mkv"
        shutil.copyfile(chapter_plan.canonical_path, copy)
        os.utime(copy, ns=(1_000_000_000, 1_000_000_000))
        chapters.publish_chapters(chapter_plan, chapter_config)
        first = _as_item(chapter_plan, 1, 2, 3)
        other = _as_item(chapter_plan, 7, 8, 9)
        other = replace(
            other,
            canonical_path=str(copy),
            source_fingerprint=get_source_fingerprint(copy),
            target=replace(other.target, source_path=str(copy)),
        )
        chapters.publish_chapters(other, chapter_config)
        run.reset_mock()
        register.reset_mock()

        for _scan in range(2):
            for copy_plan in (first, other):
                assert not chapters.chapter_work_needed(copy_plan)
                assert chapters.publish_chapters(copy_plan, chapter_config).status == "ready"

        run.assert_not_called()
        register.assert_not_called()


class TestMetadataOnlySourceChange:
    """A hard link, chmod or *arr re-import moves the source's change time but not its content."""

    @pytest.mark.parametrize("how", CTIME_ONLY_CHANGES)
    def test_a_publish_planned_before_the_change_isnt_failed(
        self, chapter_plan, chapter_config, chapter_extraction, how
    ):
        change_ctime_only(chapter_plan.canonical_path, how)

        assert chapters.publish_chapters(chapter_plan, chapter_config).status == "ready"

    @pytest.mark.parametrize("how", CTIME_ONLY_CHANGES)
    def test_the_next_scan_reuses_the_images(self, chapter_plan, chapter_config, chapter_extraction, how):
        run, _register = chapter_extraction
        assert chapters.publish_chapters(chapter_plan, chapter_config).status == "ready"
        run.reset_mock()

        change_ctime_only(chapter_plan.canonical_path, how)

        rescanned = replace(chapter_plan, source_fingerprint=get_source_fingerprint(chapter_plan.canonical_path))
        assert set(chapters._fresh_images(rescanned)) == {"1", "2"}
        assert chapters.publish_chapters(rescanned, chapter_config).status == "ready"
        run.assert_not_called()

    @pytest.mark.parametrize("how", CTIME_ONLY_CHANGES)
    def test_an_unsupported_stamp_still_skips(self, chapter_plan, chapter_config, chapter_extraction, monkeypatch, how):
        run, _register = chapter_extraction
        run.side_effect = chapters.UnsupportedChapterFormatError("Unsupported Dolby Vision")
        chapter_plan.folder = _prepare_for(chapter_plan, chapter_config, monkeypatch).folder
        chapters.publish_chapters(chapter_plan, chapter_config)

        change_ctime_only(chapter_plan.canonical_path, how)

        assert _prepare_for(chapter_plan, chapter_config, monkeypatch).outcome.status == "skipped"

    def test_a_changed_file_waits_for_plexs_new_folder_and_gets_new_images(
        self, chapter_plan, chapter_config, chapter_extraction, monkeypatch
    ):
        """Plex names the chapter folder after the file's content: a changed file gets a new, empty folder."""
        run, _register = chapter_extraction
        chapter_plan.folder = _prepare_for(chapter_plan, chapter_config, monkeypatch).folder
        assert chapters.publish_chapters(chapter_plan, chapter_config).status == "ready"

        change_source(chapter_plan.canonical_path, "size")

        assert chapters.publish_chapters(chapter_plan, chapter_config).status == "failed"
        assert (
            _prepare_for(chapter_plan, chapter_config, monkeypatch).outcome.status == "waiting"
        )  # Plex still has the old hash
        run.reset_mock()
        chapter_plan.target = replace(
            chapter_plan.target,
            bundle_hash=calculate_plex_hash(chapter_plan.canonical_path),
            source_size=Path(chapter_plan.canonical_path).stat().st_size,
        )
        rescanned = _prepare_for(chapter_plan, chapter_config, monkeypatch)
        assert rescanned.folder != chapter_plan.folder
        assert chapters._fresh_images(rescanned) == {}
        assert chapters.publish_chapters(rescanned, chapter_config).status == "ready"
        assert run.call_count == 2

    @pytest.mark.parametrize("how", ["mtime", "inode"])
    def test_same_bytes_fail_the_running_publish_but_the_next_reuses_the_thumbnails(
        self, chapter_plan, chapter_config, chapter_extraction, how
    ):
        """A touched file, or Unraid's mover giving it a new inode (#414), keeps its content and so its folder."""
        run, _register = chapter_extraction
        assert chapters.publish_chapters(chapter_plan, chapter_config).status == "ready"

        change_source(chapter_plan.canonical_path, how)

        assert chapters.publish_chapters(chapter_plan, chapter_config).status == "failed"
        run.reset_mock()
        rescanned = replace(chapter_plan, source_fingerprint=get_source_fingerprint(chapter_plan.canonical_path))
        assert chapters._fresh_images(rescanned) != {}
        assert chapters.publish_chapters(rescanned, chapter_config).status == "ready"
        assert run.call_count == 0


@pytest.mark.parametrize("output", [{}, {"plex_config_folder": ""}], ids=["no-key", "empty"])
def test_a_plex_server_without_a_config_folder_fails_only_its_chapters(
    chapter_plan, chapter_config, monkeypatch, output
):
    chapter_plan.server.path_mappings = []
    monkeypatch.setattr(
        "media_preview_generator.servers.plex_chapters.resolve_chapter_target",
        lambda *_a, **_kw: chapter_plan.target,
    )
    monkeypatch.setattr(chapters, "calculate_plex_hash", lambda _path: chapter_plan.target.bundle_hash)

    prepared = chapters.prepare_chapters(
        chapter_plan.server, SimpleNamespace(output=output), chapter_plan.canonical_path, chapter_config
    )

    assert prepared.target is None
    assert prepared.outcome.status == "failed"
    assert "Plex config folder" in prepared.outcome.message
