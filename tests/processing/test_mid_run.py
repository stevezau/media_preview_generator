"""No frames, a GPU hand-off, or a file that changes or vanishes while its previews are made."""

from __future__ import annotations

import errno
import os
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from loguru import logger

from media_preview_generator.logging_config import _app_sink_filter
from media_preview_generator.output import EmbyBifAdapter, JellyfinTrickplayAdapter
from media_preview_generator.processing.ffmpeg_exits import (
    NO_DECODER_SUMMARY,
    CodecNotSupportedError,
)
from media_preview_generator.processing.multi_server import process_canonical_path
from media_preview_generator.processing.publish_results import MultiServerStatus, PublisherStatus
from media_preview_generator.servers import (
    Library,
    ServerRegistry,
    ServerType,
)
from media_preview_generator.servers.emby import EmbyServer
from tests.conftest import CTIME_ONLY_CHANGES, SOURCE_CHANGES, change_ctime_only, change_source
from tests.helpers.ffmpeg_runs import NO_DECODER_EXIT, NO_DECODER_KEYFRAME_STDERR, NO_DECODER_STDERR
from tests.helpers.generate_images import generate_images_result
from tests.helpers.multi_server import jellyfin_config_folder, plex_config_folder
from tests.helpers.multi_server import populate_frames as _populate_frames
from tests.helpers.multi_server import seed_canonical_file as _seed_canonical_file
from tests.helpers.multi_server import server_config as _server_config
from tests.helpers.process_file import _emby_registry, _fake_extract, _video


class TestNoFrames:
    def test_returns_no_frames_when_ffmpeg_produces_zero(self, mock_config, tmp_path):
        media_dir = tmp_path / "data" / "movies"
        media_file = _seed_canonical_file(media_dir)

        registry = ServerRegistry.from_settings(
            [
                _server_config(
                    server_id="emby-1",
                    server_type=ServerType.EMBY,
                    libraries=[Library(id="1", name="Movies", remote_paths=(str(media_dir),), enabled=True)],
                )
            ],
        )

        def fake_generate_images(*args, **kwargs):
            return generate_images_result(0, error="no frames")

        with patch(
            "media_preview_generator.processing.preview_frames.generate_images",
            side_effect=fake_generate_images,
        ):
            result = process_canonical_path(
                canonical_path=str(media_file),
                registry=registry,
                config=mock_config,
            )

        assert result.status is MultiServerStatus.NO_FRAMES

    @pytest.mark.parametrize(
        ("summary", "message_says", "second_warning"),
        [
            (NO_DECODER_SUMMARY, NO_DECODER_SUMMARY, False),
            ("Conversion failed!", "FFmpeg produced 0 frames", True),
        ],
        ids=["no-decoder", "other-cause"],
    )
    def test_a_video_no_device_can_decode_is_not_reported_a_second_time(
        self, mock_config, tmp_path, summary, message_says, second_warning
    ):
        """The FFmpeg run already logged that file's one failure line; the Files panel shows the same reason."""
        media_dir = tmp_path / "data" / "movies"
        media_file = _seed_canonical_file(media_dir)
        registry = ServerRegistry.from_settings(
            [
                _server_config(
                    server_id="emby-1",
                    server_type=ServerType.EMBY,
                    libraries=[Library(id="1", name="Movies", remote_paths=(str(media_dir),), enabled=True)],
                )
            ],
        )
        job_log: list[str] = []
        app_log: list[str] = []
        sinks = [
            logger.add(lambda m: job_log.append(str(m)), level="INFO", format="{message}"),
            logger.add(
                lambda m: app_log.append(str(m)),
                level="INFO",
                format="{message}",
                filter=_app_sink_filter("INFO", console=False),
            ),
        ]
        try:
            with patch(
                "media_preview_generator.processing.preview_frames.generate_images",
                return_value=(False, 0, False, 0.1, "0.0x", summary),
            ):
                result = process_canonical_path(canonical_path=str(media_file), registry=registry, config=mock_config)
        finally:
            for sink in sinks:
                logger.remove(sink)

        assert result.status is MultiServerStatus.NO_FRAMES
        assert message_says in result.message
        # The job log says it step by step; the app log's line for the file is the FFmpeg run's, not this one.
        assert any("produced no preview frames" in line for line in job_log) is second_warning, job_log
        assert not any("produced no preview frames" in line for line in app_log), app_log

    @pytest.mark.parametrize("summary", [NO_DECODER_SUMMARY, "Conversion failed!"], ids=["no-decoder", "no-frames"])
    def test_a_file_that_yields_no_frames_is_recorded_for_library_health_until_it_works(
        self, mock_config, tmp_path, monkeypatch, summary
    ):
        from media_preview_generator.library_health import failures
        from media_preview_generator.library_health.models import Feature
        from media_preview_generator.library_health.store import HealthStore

        store = HealthStore(str(tmp_path / "health.db"))
        monkeypatch.setattr(failures, "default_store", lambda: store)
        media_dir = tmp_path / "data" / "movies"
        media_file = _seed_canonical_file(media_dir)
        registry = ServerRegistry.from_settings(
            [
                _server_config(
                    server_id="emby-1",
                    server_type=ServerType.EMBY,
                    libraries=[Library(id="1", name="Movies", remote_paths=(str(media_dir),), enabled=True)],
                )
            ],
        )

        with patch(
            "media_preview_generator.processing.preview_frames.generate_images",
            return_value=(False, 0, False, 0.1, "0.0x", summary),
        ):
            process_canonical_path(canonical_path=str(media_file), registry=registry, config=mock_config)

        assert failures.unreadable_paths(store) == {Feature.PREVIEWS: frozenset({str(media_file)})}

        store.clear_failure(Feature.PREVIEWS, str(media_file))
        failures.record_failure((Feature.PREVIEWS,), str(media_file), "x")
        with patch(
            "media_preview_generator.processing.preview_frames.generate_images",
            return_value=generate_images_result(3),
        ):
            process_canonical_path(canonical_path=str(media_file), registry=registry, config=mock_config)

        assert failures.unreadable_paths(store) == {}

    @pytest.mark.parametrize("keyframe_gap", [1.0, None], ids=["keyframe", "full-decode"])
    def test_ffmpegs_own_no_decoder_failure_ends_the_file_without_a_second_report(
        self, mock_config, tmp_path, keyframe_gap
    ):
        """The real ``generate_images`` over a fake FFmpeg process: what it returns is what ends the file here."""
        from media_preview_generator.processing.failures import failure_scope

        media_dir = tmp_path / "data" / "movies"
        media_file = _seed_canonical_file(media_dir)
        registry = ServerRegistry.from_settings(
            [
                _server_config(
                    server_id="emby-1",
                    server_type=ServerType.EMBY,
                    libraries=[Library(id="1", name="Movies", remote_paths=(str(media_dir),), enabled=True)],
                )
            ],
        )
        runs: list[bool] = []

        def popen(args, **kwargs):
            keyframe_only = "nokey" in args
            runs.append(keyframe_only)
            kwargs["stderr"].write(
                "\n".join(NO_DECODER_KEYFRAME_STDERR if "-skip_frame:v" in args else NO_DECODER_STDERR) + "\n"
            )
            kwargs["stderr"].flush()
            proc = MagicMock(pid=4242, returncode=NO_DECODER_EXIT)
            proc.poll.return_value = NO_DECODER_EXIT
            return proc

        track = MagicMock(hdr_format=None, transfer_characteristics=None, duration=2_523_000)
        warnings: list[str] = []
        sink = logger.add(lambda m: warnings.append(str(m)), level="WARNING", format="{message}")
        try:
            with (
                failure_scope("no-decoder-job"),
                patch("media_preview_generator.processing.media_details.MediaInfo") as mediainfo,
                patch("media_preview_generator.processing.generator.probe_max_keyframe_gap", return_value=keyframe_gap),
                patch("media_preview_generator.processing.ffmpeg_runner.subprocess.Popen", side_effect=popen),
                # Asked once per process through the same Popen: the first test of a worker would meet the fake here.
                patch("media_preview_generator.utils._setpriv_checked", return_value=None),
            ):
                mediainfo.parse.return_value = MagicMock(video_tracks=[track])
                result = process_canonical_path(canonical_path=str(media_file), registry=registry, config=mock_config)
        finally:
            logger.remove(sink)

        assert runs == [keyframe_gap is not None], "one FFmpeg run, no rerun"
        assert result.status is MultiServerStatus.NO_FRAMES
        assert result.message == NO_DECODER_SUMMARY
        assert not any("produced no preview frames" in line for line in warnings), warnings


class TestSourceVanishesDuringGeneration:
    """A file that's there for the up-front check and gone by the time its frames are read ends like one that was
    never there: replaced by a newer file, or not found and retried. It isn't a corrupt video.

    Production: Sonarr replaced an episode two seconds after its job passed the check; the job
    logged an ERROR with a traceback ("Common causes: corrupt video file…") and the file was marked failed.
    """

    OLD = "The Drop (2026) - S01E04 - The Big Push [HDR10].mkv"
    NEW = "The Drop (2026) - S01E04 - The Big Push [DV HDR10Plus]-RAWR.mkv"

    @staticmethod
    def _season(tmp_path: Path) -> Path:
        root = tmp_path / "tv"
        _video(root / "Other Show (2019)" / "Season 01" / "Other Show (2019) - S01E01 - Pilot.mkv")
        return root / "The Drop (2026)" / "Season 01"

    @staticmethod
    def _run(source: Path, config, tmp_path: Path, generate):
        """Run ``source`` with ``generate`` standing in for FFmpeg; returns the result and the (level, message) log."""
        config.tmp_folder = str(tmp_path / "cache")
        registry = _emby_registry(tmp_path / "tv")
        records: list[tuple[str, str]] = []
        sink = logger.add(lambda m: records.append((m.record["level"].name, m.record["message"])), level="DEBUG")
        try:
            with patch(
                "media_preview_generator.processing.preview_frames.generate_images", side_effect=generate
            ) as mock_generate:
                result = process_canonical_path(canonical_path=str(source), registry=registry, config=config)
        finally:
            logger.remove(sink)
        return result, records, mock_generate

    @staticmethod
    def _vanish_then_raise(source: Path, exc: Exception, *, replacement: Path | None = None):
        def generate(*_args, **_kwargs):
            source.unlink()
            if replacement is not None:
                _video(replacement)
            raise exc

        return generate

    @pytest.mark.parametrize(
        "exc",
        [
            FileNotFoundError("no such file"),
            RuntimeError("ffmpeg exited 1"),
            CodecNotSupportedError("GPU processing failed", kind="stopped_part_way"),
        ],
        ids=["file-not-found", "another-error", "gpu-hand-off"],
    )
    def test_replaced_while_generating_ends_as_replaced_by_a_newer_file(self, mock_config, tmp_path, exc):
        season = self._season(tmp_path)
        source = _video(season / self.OLD)

        result, records, mock_generate = self._run(
            source,
            mock_config,
            tmp_path,
            self._vanish_then_raise(source, exc, replacement=season / self.NEW),
        )

        mock_generate.assert_called_once()
        assert result.status is MultiServerStatus.SKIPPED_SOURCE_GONE
        assert result.message == f"Skipped: replaced by a newer file ({self.NEW})"
        assert result.canonical_path == str(source)
        assert result.publishers == []
        assert [message for level, message in records if level in ("WARNING", "ERROR")] == []

    @pytest.mark.parametrize(
        "exc",
        [
            FileNotFoundError("no such file"),
            RuntimeError("ffmpeg exited 1"),
            CodecNotSupportedError("GPU processing failed", kind="stopped_part_way"),
        ],
        ids=["file-not-found", "another-error", "gpu-hand-off"],
    )
    def test_gone_while_generating_without_a_replacement_is_retryable_not_found(self, mock_config, tmp_path, exc):
        season = self._season(tmp_path)
        _video(season / "The Drop (2026) - S01E03 - Family Matters.mkv")
        source = _video(season / self.OLD)

        result, records, _ = self._run(source, mock_config, tmp_path, self._vanish_then_raise(source, exc))

        assert result.status is MultiServerStatus.SKIPPED_FILE_NOT_FOUND
        assert result.message == f"Source file not found: {source}"
        assert result.publishers == []
        assert [level for level, _ in records if level == "ERROR"] == []
        warnings = [message for level, message in records if level == "WARNING"]
        assert len(warnings) == 1
        assert warnings[0].startswith(f"Source video file is missing on disk: {source}.")

    @pytest.mark.parametrize("node", [False, True], ids=["app", "node"])
    def test_gone_while_ffmpeg_reports_zero_frames_ends_as_replaced(self, mock_config, tmp_path, node):
        """The real ``generate_images`` runs over a fake FFmpeg that finds the file gone: no failure line or record.

        A node keeps both (its disk may differ from the app's); the app still ends the file as replaced.
        """
        from media_preview_generator.processing import failures as failures_mod
        from media_preview_generator.processing import generator, media_details

        season = self._season(tmp_path)
        source = _video(season / self.OLD)
        gone = [
            "[in#0 @ 0x1] Error opening input: No such file or directory",
            "Error opening input files: No such file",
        ]

        def fake_runner(**_kwargs):
            def run(*_args, **_run_kwargs):
                source.unlink()
                _video(season / self.NEW)
                return 254, 1.0, "0x", list(gone)

            return run

        def generate(*args, **kwargs):
            with (
                patch.object(media_details, "MediaInfo") as mock_mediainfo,
                patch.object(generator, "probe_max_keyframe_gap", return_value=None),
                patch("media_preview_generator.processing.ffmpeg_runner.create_ffmpeg_runner", fake_runner),
                patch.object(generator, "is_node_mode", return_value=node),
            ):
                mock_mediainfo.parse.return_value = MagicMock(video_tracks=[MagicMock(hdr_format=None)])
                return generator.generate_images(*args, **kwargs)

        with failures_mod.failure_scope("gone-mid-run"):
            result, records, _ = self._run(source, mock_config, tmp_path, generate)
            recorded = failures_mod.get_failures()
            failures_mod.clear_failures()

        assert result.status is MultiServerStatus.SKIPPED_SOURCE_GONE
        assert result.message == f"Skipped: replaced by a newer file ({self.NEW})"
        assert len(recorded) == (1 if node else 0)
        errors = [message for level, message in records if level == "ERROR"]
        assert len(errors) == (1 if node else 0)

    @pytest.mark.parametrize("replaced", [True, False], ids=["replaced", "not-replaced"])
    def test_outcome_matches_a_file_missing_at_the_up_front_check(self, mock_config, tmp_path, replaced):
        season = self._season(tmp_path)
        _video(season / "The Drop (2026) - S01E03 - Family Matters.mkv")
        source = _video(season / self.OLD)
        replacement = season / self.NEW if replaced else None

        during, _, _ = self._run(
            source,
            mock_config,
            tmp_path,
            self._vanish_then_raise(source, FileNotFoundError("no such file"), replacement=replacement),
        )
        up_front, _, mock_generate = self._run(source, mock_config, tmp_path, AssertionError)

        mock_generate.assert_not_called()
        assert during == up_front

    @pytest.mark.parametrize(
        "exc",
        [RuntimeError("ffmpeg exited 1"), FileNotFoundError("ffmpeg: no such file")],
        ids=["another-error", "file-not-found-for-something-else"],
    )
    def test_failure_with_the_file_still_on_disk_is_still_a_failure(self, mock_config, tmp_path, exc):
        season = self._season(tmp_path)
        source = _video(season / self.OLD)
        _video(season / self.NEW)

        def generate(*_args, **_kwargs):
            raise exc

        result, records, _ = self._run(source, mock_config, tmp_path, generate)

        assert result.status is MultiServerStatus.FAILED
        assert result.message == f"Frame generation failed: {exc}"
        errors = [message for level, message in records if level == "ERROR"]
        assert len(errors) == 1
        assert errors[0].startswith(f"Could not extract preview frames from {source} ({type(exc).__name__}: {exc}).")


class TestAWorkingFolderThatRefusesTheThumbnails:
    """FFmpeg couldn't write the thumbnails: the folder's condition, not a corrupt video, and nothing is published."""

    @pytest.mark.parametrize(
        ("code", "said"),
        [
            (errno.ENOSPC, "is full (No space left on device). Free up space there"),
            (errno.EROFS, "is read-only"),
            (
                errno.EACCES,
                "can't be written to (Permission denied). Let the app's user write to it (in Docker, check PUID and "
                "PGID)",
            ),
        ],
        ids=["full", "read-only", "no-permission"],
    )
    def test_the_file_fails_naming_the_folder_and_publishes_nothing(self, mock_config, tmp_path, code, said):
        from media_preview_generator.processing.ffmpeg_exits import WorkingFolderError

        season = TestSourceVanishesDuringGeneration._season(tmp_path)
        source = _video(season / TestSourceVanishesDuringGeneration.OLD)
        folder = str(tmp_path / "cache" / "frame_cache" / "frames-x")

        def generate(*_args, **_kwargs):
            raise WorkingFolderError(code, os.strerror(code), folder)

        result, records, _ = TestSourceVanishesDuringGeneration._run(source, mock_config, tmp_path, generate)

        assert result.status is MultiServerStatus.FAILED
        assert result.message.startswith(f"Couldn't write the thumbnails: the working folder {folder} {said}")
        # The working folder is the one TMP_FOLDER seeded, so a bigger disk goes there, not at the system's temp folder.
        assert result.message.endswith(f", or mount a bigger, writable disk at {tmp_path / 'cache'}.")
        assert result.publishers == []
        assert not list((tmp_path / "tv").rglob("*.bif"))
        errors = [message for level, message in records if level == "ERROR"]
        assert errors == [f"{source}: {result.message}"], "no 'corrupt video' traceback"

    def test_an_ffmpeg_that_could_not_start_fails_the_file_saying_so(self, mock_config, tmp_path):
        from media_preview_generator.processing.ffmpeg_exits import FfmpegStartError

        season = TestSourceVanishesDuringGeneration._season(tmp_path)
        source = _video(season / TestSourceVanishesDuringGeneration.OLD)

        def generate(*_args, **_kwargs):
            raise FfmpegStartError("Couldn't start FFmpeg: ffmpeg: Permission denied")

        result, records, _ = TestSourceVanishesDuringGeneration._run(source, mock_config, tmp_path, generate)

        assert result.status is MultiServerStatus.FAILED
        assert result.message == "Couldn't start FFmpeg: ffmpeg: Permission denied"
        errors = [message for level, message in records if level == "ERROR"]
        assert errors == [f"{source}: {result.message}"], "no 'corrupt video' traceback"


class TestGpuHandOffAnnouncementNamesItsCause:
    """The INFO line announcing a CPU retry says why the GPU run was handed off: a codec, a run that stopped part-way,
    an I/O error (the video's disk or share, or the working folder: the line names both), a stall, a signal, or the
    GPU's decoder or filters. Only a codec is "a normal fallback for codecs your GPU doesn't support"."""

    @pytest.mark.parametrize(
        ("kind", "said", "not_said"),
        [
            ("codec", ["could not handle the codec"], None),
            ("stopped_part_way", ["stopped part-way"], "codec"),
            ("io_error", ["I/O error", "disk or network share", "working folder"], "codec"),
            ("stall", ["stopped making progress"], "codec"),
            ("hwaccel", ["decoder or filters"], "codec"),
            ("signal", ["stopped by a signal"], "codec"),
        ],
    )
    def test_the_announcement_words_the_real_cause(self, mock_config, tmp_path, kind, said, not_said):
        from media_preview_generator.processing.ffmpeg_exits import CodecNotSupportedError

        media_file = _seed_canonical_file(tmp_path / "movies" / "Film (2024)")
        registry = ServerRegistry.from_settings(
            [
                _server_config(
                    server_id="jellyfin-1",
                    server_type=ServerType.JELLYFIN,
                    libraries=[Library(id="2", name="Movies", remote_paths=(str(tmp_path / "movies"),), enabled=True)],
                ),
            ],
        )
        lines: list[str] = []
        sink = logger.add(lambda m: lines.append(m.record["message"]), level="INFO")
        try:
            with (
                patch(
                    "media_preview_generator.processing.preview_frames.generate_images",
                    side_effect=CodecNotSupportedError("GPU processing failed", kind=kind),
                ),
                pytest.raises(CodecNotSupportedError),
            ):
                process_canonical_path(
                    canonical_path=str(media_file), registry=registry, config=mock_config, gpu="NVIDIA"
                )
        finally:
            logger.remove(sink)
        (announced,) = [line for line in lines if said[0] in line]
        assert all(fragment in announced for fragment in said) and str(media_file) in announced, announced
        # The worker says where the file goes next: another GPU, or its CPU.
        assert "CPU" not in announced.replace("the CPU run too", ""), announced
        if not_said:
            assert not_said not in announced


class TestSourceChangesMidRun:
    """A hard link, chmod or *arr re-import mid-run moves only the change time; a real change still stops the run."""

    @staticmethod
    def _run(tmp_path, config, monkeypatch, change, when):
        import requests

        from media_preview_generator.output.plex_bundle import PlexBundleAdapter

        media_file = _seed_canonical_file(tmp_path / "media")
        destination = plex_config_folder(tmp_path / "plex")
        registry = ServerRegistry.from_settings(
            [
                _server_config(
                    server_id="plex-1",
                    server_type=ServerType.PLEX,
                    libraries=[Library(id="1", name="Movies", remote_paths=(str(media_file.parent),), enabled=True)],
                    output={"adapter": "plex_bundle", "plex_config_folder": str(destination)},
                )
            ]
        )
        monkeypatch.setattr(
            requests.sessions.Session, "request", MagicMock(side_effect=requests.ConnectionError("Plex offline"))
        )
        changes, extracted = [], []

        def change_once():
            if not changes:
                changes.append(when)
                change(media_file)

        def extract(video_file, output_folder, *args, **kwargs):
            _populate_frames(output_folder, count=3)
            extracted.append(True)
            if when == "extracting":
                change_once()
            return generate_images_result(3)

        # Output paths are also resolved before extraction, for the freshness check; only the publish-time ones count.
        for method, stage in (("compute_output_paths", "resolving"), ("publish", "publishing")):
            real = getattr(PlexBundleAdapter, method)

            def after(self, *args, _real=real, _stage=stage, **kwargs):
                result = _real(self, *args, **kwargs)
                if when == _stage and extracted:
                    change_once()
                return result

            monkeypatch.setattr(PlexBundleAdapter, method, after)

        with patch("media_preview_generator.processing.preview_frames.generate_images", side_effect=extract):
            result = process_canonical_path(canonical_path=str(media_file), registry=registry, config=config)
        assert changes == [when]
        return result

    @pytest.mark.parametrize("when", ["extracting", "resolving", "publishing"])
    @pytest.mark.parametrize("how", CTIME_ONLY_CHANGES)
    def test_metadata_only_change_still_publishes(
        self, mock_config, tmp_path, monkeypatch, queued_plex_refresh, how, when
    ):
        result = self._run(tmp_path, mock_config, monkeypatch, lambda path: change_ctime_only(path, how), when)

        assert result.status is MultiServerStatus.PUBLISHED, result.message
        assert result.publishers[0].status is PublisherStatus.PUBLISHED

    @pytest.mark.parametrize(
        ("when", "message"),
        [
            ("extracting", "Source file changed during processing"),
            ("resolving", "Source file changed while resolving preview output"),
            ("publishing", "Source file changed while publishing previews"),
        ],
    )
    @pytest.mark.parametrize("how", SOURCE_CHANGES)
    def test_real_change_fails_the_run(
        self, mock_config, tmp_path, monkeypatch, queued_plex_refresh, how, when, message
    ):
        result = self._run(tmp_path, mock_config, monkeypatch, lambda path: change_source(path, how), when)

        assert result.status is MultiServerStatus.FAILED
        assert message in " ".join([result.message or "", *(p.message or "" for p in result.publishers)])


class TestSourceReplacedWhileItsPreviewsAreChecked:
    """Every preview looks current, but the file is replaced during that check: the run must not answer "already done"
    for the old file's previews, or they stay until something queues the file again."""

    @pytest.mark.parametrize("check_only", [True, False])
    def test_the_run_fails_and_the_server_is_not_refreshed(self, mock_config, tmp_path, check_only):
        from media_preview_generator.processing import preview_frames, preview_publish, preview_sources

        media_file = _seed_canonical_file(tmp_path / "media")
        registry = ServerRegistry.from_settings(
            [
                _server_config(
                    server_id="emby-1",
                    server_type=ServerType.EMBY,
                    libraries=[Library(id="1", name="Movies", remote_paths=(str(media_file.parent),), enabled=True)],
                )
            ]
        )
        with (
            patch.object(preview_frames, "generate_images", side_effect=_fake_extract(3)),
            patch.object(EmbyServer, "trigger_refresh"),
        ):
            process_canonical_path(str(media_file), registry, mock_config)
        real_fresh = preview_sources.outputs_fresh

        def fresh_then_replaced(*args):
            answer = real_fresh(*args)
            assert answer is True
            change_source(media_file, "size")
            return answer

        with (
            patch.object(preview_publish, "outputs_fresh", side_effect=fresh_then_replaced),
            patch.object(EmbyServer, "trigger_refresh") as refresh,
        ):
            result = process_canonical_path(str(media_file), registry, mock_config, check_only=check_only)

        assert result.status is MultiServerStatus.FAILED
        assert result.message.startswith("Source file changed during processing")
        refresh.assert_not_called()


class TestReplacedWhileASidecarIsWritten:
    """The file is replaced while its preview is packed beside it (F1015): the preview left there is the old file's,
    so the next run has to make it again."""

    @pytest.mark.parametrize(
        ("server_type", "output"),
        [
            (ServerType.EMBY, {"adapter": "emby_sidecar"}),
            (ServerType.JELLYFIN, {"adapter": "jellyfin_trickplay"}),
            (ServerType.JELLYFIN, {"adapter": "jellyfin_trickplay", "save_with_media": False}),
        ],
        ids=["emby", "jellyfin", "jellyfin-off-media"],
    )
    def test_next_run_makes_the_preview_again(self, mock_config, tmp_path, monkeypatch, server_type, output):
        media_file = _seed_canonical_file(tmp_path / "media")
        if output.get("save_with_media") is False:
            output = {**output, "jellyfin_config_folder": str(jellyfin_config_folder(tmp_path / "jellyfin"))}
        registry = ServerRegistry.from_settings(
            [
                _server_config(
                    server_id="srv-1",
                    server_type=server_type,
                    libraries=[Library(id="1", name="Movies", remote_paths=(str(media_file.parent),), enabled=True)],
                    output=output,
                )
            ]
        )
        server = registry.get("srv-1")
        monkeypatch.setattr(server, "trigger_refresh", MagicMock())
        monkeypatch.setattr(server, "refresh_if_file_changed", MagicMock())
        monkeypatch.setattr(server, "register_preview", MagicMock(return_value=True))
        adapter_class = EmbyBifAdapter if server_type is ServerType.EMBY else JellyfinTrickplayAdapter
        real_publish = adapter_class.publish
        replaced = []

        def publish_then_replace(self, *args, **kwargs):
            real_publish(self, *args, **kwargs)
            if not replaced:
                replaced.append(True)
                change_source(media_file, SOURCE_CHANGES[0])

        monkeypatch.setattr(adapter_class, "publish", publish_then_replace)
        extracted = []

        def extract(video_file, output_folder, *args, **kwargs):
            _populate_frames(output_folder, count=3)
            extracted.append(True)
            return generate_images_result(3)

        def run():
            with patch("media_preview_generator.processing.preview_frames.generate_images", side_effect=extract):
                return process_canonical_path(
                    canonical_path=str(media_file),
                    registry=registry,
                    config=mock_config,
                    item_id_by_server={"srv-1": "0123456789abcdef0123456789abcdef"},
                )

        first = run()
        assert first.status is MultiServerStatus.FAILED
        assert "Source file changed while publishing previews" in first.publishers[0].message
        assert first.publishers[0].output_paths[0].exists()

        second = run()
        assert len(extracted) == 2
        assert second.publishers[0].status is PublisherStatus.PUBLISHED, second.message
