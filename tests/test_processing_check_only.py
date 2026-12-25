"""Tests for ``process_canonical_path(check_only=True)``.

``check_only`` runs every pre-FFmpeg step a normal call would (publisher
resolution, source-missing probe, the all-fresh short-circuit and its side
effects) and then stops at the FFmpeg boundary,
returning :attr:`MultiServerStatus.NEEDS_GENERATION` instead of extracting
frames. Terminal outcomes (SKIPPED, PUBLISHED pending-registration, NO_OWNERS,
SKIPPED_FILE_NOT_FOUND) return exactly as they do without the flag.

The orchestrator's high-concurrency scan phase relies on this so the heavy
FFmpeg path can only run once a (capped) generation permit is held — see
``jobs/orchestrator.py``.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from media_preview_generator.processing.frame_cache import reset_frame_cache
from media_preview_generator.processing.multi_server import (
    MultiServerStatus,
    process_canonical_path,
)
from media_preview_generator.servers import (
    Library,
    ServerRegistry,
    ServerType,
)
from tests.helpers.multi_server import populate_frames, server_config


@pytest.fixture(autouse=True)
def _reset_frame_cache_singleton():
    reset_frame_cache()
    yield
    reset_frame_cache()


@pytest.fixture
def mock_config_for_processing(mock_config, tmp_path):
    mock_config.working_tmp_folder = str(tmp_path / "tmp")
    mock_config.tmp_folder = str(tmp_path / "tmp")
    return mock_config


def _emby_registry(tmp_path) -> ServerRegistry:
    """A single Emby server owning ``tmp_path/movies``.

    Emby uses the filename-derived sidecar adapter (no item-id lookup, no
    network), which keeps these tests deterministic and offline.
    """
    return ServerRegistry.from_settings(
        [
            {
                "id": "emby-1",
                "type": ServerType.EMBY.value,
                "name": "emby-1",
                "enabled": True,
                "url": "http://x",
                "auth": {"token": "t", "method": "api_key", "api_key": "k"},
                "libraries": [
                    {
                        "id": "1",
                        "name": "Movies",
                        "remote_paths": [str(tmp_path / "movies")],
                        "enabled": True,
                    }
                ],
                "exclude_paths": [],
                "output": {
                    "adapter": "emby_sidecar",
                    "plex_config_folder": "/cfg",
                    "width": 320,
                    "frame_interval": 10,
                },
            }
        ]
    )


def _seed_media(tmp_path, name: str = "Foo (2024).mkv"):
    media_dir = tmp_path / "movies"
    media_dir.mkdir(parents=True, exist_ok=True)
    media_file = media_dir / name
    media_file.write_bytes(b"placeholder")
    return media_file


class TestCheckOnlyTerminalOutcomes:
    """Terminal (non-generation) outcomes return as-is under check_only."""

    def test_no_owners_returns_terminal_not_needs_generation(self, mock_config_for_processing):
        result = process_canonical_path(
            canonical_path="/nope/Foo.mkv",
            registry=ServerRegistry(),
            config=mock_config_for_processing,
            check_only=True,
        )
        assert result.status is MultiServerStatus.NO_OWNERS

    def test_source_missing_returns_file_not_found(self, mock_config_for_processing, tmp_path):
        # Registry owns the folder, but no file exists on disk there.
        registry = _emby_registry(tmp_path)
        missing = str(tmp_path / "movies" / "Ghost (2024).mkv")
        result = process_canonical_path(
            canonical_path=missing,
            registry=registry,
            config=mock_config_for_processing,
            check_only=True,
        )
        assert result.status is MultiServerStatus.SKIPPED_FILE_NOT_FOUND

    def test_all_fresh_returns_skipped_without_ffmpeg(self, mock_config_for_processing, tmp_path):
        registry = _emby_registry(tmp_path)
        media_file = _seed_media(tmp_path)
        with (
            patch(
                "media_preview_generator.processing.multi_server.outputs_fresh_for_source",
                return_value=True,
            ),
            patch("media_preview_generator.processing.multi_server.generate_images") as mock_gen,
        ):
            result = process_canonical_path(
                canonical_path=str(media_file),
                registry=registry,
                config=mock_config_for_processing,
                check_only=True,
            )
        assert result.status is MultiServerStatus.SKIPPED
        mock_gen.assert_not_called()

    def test_pending_registration_returns_published_not_needs_generation(self, mock_config_for_processing, tmp_path):
        registry = _emby_registry(tmp_path)
        media_file = _seed_media(tmp_path)
        # Force the "outputs fresh but server still needs item registration"
        # branch: all paths fresh, and the server is classified as needing
        # registration with an unresolved id. That yields a PUBLISHED
        # (pending) aggregate — terminal, NOT NEEDS_GENERATION.
        with (
            patch(
                "media_preview_generator.processing.multi_server.outputs_fresh_for_source",
                return_value=True,
            ),
            patch(
                "media_preview_generator.processing.multi_server._server_needs_item_registration",
                return_value=True,
            ),
            patch("media_preview_generator.processing.multi_server.generate_images") as mock_gen,
        ):
            result = process_canonical_path(
                canonical_path=str(media_file),
                registry=registry,
                config=mock_config_for_processing,
                check_only=True,
            )
        assert result.status is MultiServerStatus.PUBLISHED
        mock_gen.assert_not_called()


class TestCheckOnlyNeedsGeneration:
    """Items that genuinely need FFmpeg report NEEDS_GENERATION and run none."""

    def test_stale_output_returns_needs_generation_without_ffmpeg(self, mock_config_for_processing, tmp_path):
        registry = _emby_registry(tmp_path)
        media_file = _seed_media(tmp_path)
        with (
            patch(
                "media_preview_generator.processing.multi_server.outputs_fresh_for_source",
                return_value=False,
            ),
            patch("media_preview_generator.processing.multi_server.generate_images") as mock_gen,
        ):
            result = process_canonical_path(
                canonical_path=str(media_file),
                registry=registry,
                config=mock_config_for_processing,
                check_only=True,
            )
        assert result.status is MultiServerStatus.NEEDS_GENERATION
        mock_gen.assert_not_called()

    def test_regenerate_returns_needs_generation_without_ffmpeg(self, mock_config_for_processing, tmp_path):
        registry = _emby_registry(tmp_path)
        media_file = _seed_media(tmp_path)
        with patch("media_preview_generator.processing.multi_server.generate_images") as mock_gen:
            result = process_canonical_path(
                canonical_path=str(media_file),
                registry=registry,
                config=mock_config_for_processing,
                regenerate=True,
                check_only=True,
            )
        assert result.status is MultiServerStatus.NEEDS_GENERATION
        mock_gen.assert_not_called()


class TestRegenerateKeepsTheOldNote:
    """A preview without a note counts as current, so a regenerate that hasn't replaced a preview must leave its note:
    otherwise a failed or cancelled run passes off the preview of an earlier file as current (F0998)."""

    @staticmethod
    def _registry(tmp_path, server_type: ServerType) -> ServerRegistry:
        movies = str(tmp_path / "movies")
        return ServerRegistry.from_settings(
            [
                server_config(
                    server_id="one",
                    server_type=server_type,
                    libraries=[Library(id="1", name="Movies", remote_paths=(movies,), enabled=True)],
                )
            ]
        )

    @staticmethod
    def _run(media_file, registry, config, *, succeeds: bool = True, **kwargs):
        def generate(video_file, output_folder, *args, **generate_kwargs):
            if not succeeds:
                raise RuntimeError("FFmpeg failed")
            populate_frames(output_folder, count=3)
            return (True, 3, "h264", 1.0, 30.0, None)

        with patch("media_preview_generator.processing.multi_server.generate_images", side_effect=generate):
            return process_canonical_path(str(media_file), registry, config, **kwargs)

    @pytest.mark.parametrize("server_type", [ServerType.EMBY, ServerType.JELLYFIN])
    @pytest.mark.parametrize("check_only", [True, False])
    def test_a_regenerate_that_publishes_nothing_keeps_the_note_of_a_replaced_file(
        self, mock_config_for_processing, tmp_path, server_type, check_only
    ):
        registry = self._registry(tmp_path, server_type)
        media_file = _seed_media(tmp_path)
        self._run(media_file, registry, mock_config_for_processing)
        (note,) = media_file.parent.rglob("*.meta")
        before = note.read_bytes()
        media_file.write_bytes(b"a different, longer video")

        self._run(
            media_file,
            registry,
            mock_config_for_processing,
            succeeds=False,
            regenerate=True,
            check_only=check_only,
        )

        assert note.read_bytes() == before
        next_check = self._run(media_file, registry, mock_config_for_processing, check_only=True)
        assert next_check.status is MultiServerStatus.NEEDS_GENERATION


class TestCheckOnlyDoesNotChangeNormalPath:
    """Sanity: default check_only=False still extracts frames for stale items.

    Guards against the boundary insertion accidentally short-circuiting the
    real generation path.
    """

    def test_normal_call_still_generates_when_stale(self, mock_config_for_processing, tmp_path):
        registry = _emby_registry(tmp_path)
        media_file = _seed_media(tmp_path)

        def fake_generate_images(video_file, output_folder, *args, **kwargs):
            from pathlib import Path as _P

            _P(output_folder).mkdir(parents=True, exist_ok=True)
            (_P(output_folder) / "00000.jpg").write_bytes(b"\xff\xd8\xff" + b"\x00" * 64)
            return (True, 1, "h264", 1.0, 30.0, None)

        with (
            patch(
                "media_preview_generator.processing.multi_server.outputs_fresh_for_source",
                return_value=False,
            ),
            patch(
                "media_preview_generator.processing.multi_server.generate_images",
                side_effect=fake_generate_images,
            ) as mock_gen,
        ):
            result = process_canonical_path(
                canonical_path=str(media_file),
                registry=registry,
                config=mock_config_for_processing,
                # check_only defaults to False
            )
        mock_gen.assert_called()
        assert result.status is not MultiServerStatus.NEEDS_GENERATION


class TestPhaseLabelByMode:
    """The pre-FFmpeg freshness probe is shared by the checking stage and the
    generation worker, but its phase label must differ. "Checking existing
    previews…" is the checking stage's identity (check_only=True, own threads);
    a generation worker running the same probe must read as preparing to
    generate, not "checking" — otherwise the worker card shows the old
    "GPU worker stuck checking" symptom (regression: webhook job 68a110ee).
    """

    def test_check_only_pass_is_labelled_checking(self, mock_config_for_processing, tmp_path):
        registry = _emby_registry(tmp_path)
        media_file = _seed_media(tmp_path)
        phases: list[str] = []
        with patch(
            "media_preview_generator.processing.multi_server.outputs_fresh_for_source",
            return_value=False,
        ):
            process_canonical_path(
                canonical_path=str(media_file),
                registry=registry,
                config=mock_config_for_processing,
                check_only=True,
                phase_callback=phases.append,
            )
        assert "Checking existing previews…" in phases
        assert "Preparing to generate…" not in phases

    def test_generation_pass_is_not_labelled_checking(self, mock_config_for_processing, tmp_path):
        registry = _emby_registry(tmp_path)
        media_file = _seed_media(tmp_path)
        phases: list[str] = []

        def fake_generate_images(video_file, output_folder, *args, **kwargs):
            from pathlib import Path as _P

            _P(output_folder).mkdir(parents=True, exist_ok=True)
            (_P(output_folder) / "00000.jpg").write_bytes(b"\xff\xd8\xff" + b"\x00" * 64)
            return (True, 1, "h264", 1.0, 30.0, None)

        with (
            patch(
                "media_preview_generator.processing.multi_server.outputs_fresh_for_source",
                return_value=False,
            ),
            patch(
                "media_preview_generator.processing.multi_server.generate_images",
                side_effect=fake_generate_images,
            ),
        ):
            process_canonical_path(
                canonical_path=str(media_file),
                registry=registry,
                config=mock_config_for_processing,
                check_only=False,
                phase_callback=phases.append,
            )
        assert "Preparing to generate…" in phases
        assert "Checking existing previews…" not in phases


class TestCancellationDuringGeneration:
    """A cancelled FFmpeg run (job cancelled / container restart mid-extract)
    raises CancellationError. It must propagate as cancellation — NOT be
    swallowed into a FAILED result with a misleading "corrupt video file"
    traceback (the worker's CancellationError handler records it cleanly).
    Regression: a cancelled scan logged a scary diagnostic traceback +
    "Common causes: corrupt video file…" advice.
    """

    def test_cancellation_reraises_not_swallowed_as_failed(self, mock_config_for_processing, tmp_path):
        from media_preview_generator.processing.generator import CancellationError

        registry = _emby_registry(tmp_path)
        media_file = _seed_media(tmp_path)
        with (
            patch(
                "media_preview_generator.processing.multi_server.outputs_fresh_for_source",
                return_value=False,
            ),
            patch(
                "media_preview_generator.processing.multi_server.generate_images",
                side_effect=CancellationError("cancelled"),
            ),
            pytest.raises(CancellationError),
        ):
            process_canonical_path(
                canonical_path=str(media_file),
                registry=registry,
                config=mock_config_for_processing,
                check_only=False,
            )


class TestAlreadyDoneFilesLogAtDebug:
    """A scheduled scan's checking stage visits every file, most of them already done: 3 of the 4 INFO lines per such
    file came from here, which dominated the INFO log. The checking stage's breadcrumbs and
    the "already fresh" line are DEBUG; a worker's dispatch (a file being generated) keeps its INFO breadcrumbs."""

    _LINES = ("Processing previews for", "1 server(s) hold", "All previews for")

    def _levels(self, mock_config_for_processing, tmp_path, *, check_only):
        from loguru import logger

        registry = _emby_registry(tmp_path)
        media_file = _seed_media(tmp_path)
        records: list[tuple[str, str]] = []
        sink = logger.add(lambda m: records.append((m.record["level"].name, m.record["message"])), level="DEBUG")
        try:
            with (
                patch("media_preview_generator.processing.multi_server.outputs_fresh_for_source", return_value=True),
                patch("media_preview_generator.processing.multi_server.generate_images") as mock_gen,
            ):
                result = process_canonical_path(
                    canonical_path=str(media_file),
                    registry=registry,
                    config=mock_config_for_processing,
                    check_only=check_only,
                )
        finally:
            logger.remove(sink)
        assert result.status is MultiServerStatus.SKIPPED
        mock_gen.assert_not_called()
        return {prefix: [lvl for lvl, msg in records if msg.startswith(prefix)] for prefix in self._LINES}

    def test_checking_stage_logs_an_already_done_file_at_debug_only(self, mock_config_for_processing, tmp_path):
        levels = self._levels(mock_config_for_processing, tmp_path, check_only=True)
        assert levels == {prefix: ["DEBUG"] for prefix in self._LINES}

    def test_worker_dispatch_keeps_its_info_breadcrumbs(self, mock_config_for_processing, tmp_path):
        levels = self._levels(mock_config_for_processing, tmp_path, check_only=False)
        assert levels == {
            "Processing previews for": ["INFO"],
            "1 server(s) hold": ["INFO"],
            "All previews for": ["DEBUG"],
        }


class TestServerHashTrustFlag:
    """Scans may take the server's bundle hash; webhooks (``source`` set) must read the file."""

    @pytest.mark.parametrize(
        ("source", "config_attrs", "expected"),
        [
            (None, {}, True),
            ("radarr", {}, False),
            # The dispatcher check stage passes no ``source``; the job's config carries the webhook flags.
            (None, {"webhook_source": "sonarr"}, False),
            (None, {"webhook_paths": ["/data/Movies/Foo.mkv"]}, False),
        ],
    )
    def test_bundle_flag_follows_dispatch_origin(
        self, mock_config_for_processing, tmp_path, source, config_attrs, expected
    ):
        from media_preview_generator.output.emby_sidecar import EmbyBifAdapter

        # A real Config defaults both to None; the MagicMock would otherwise report them as truthy.
        mock_config_for_processing.webhook_source = None
        mock_config_for_processing.webhook_paths = None
        for name, value in config_attrs.items():
            setattr(mock_config_for_processing, name, value)

        registry = _emby_registry(tmp_path)
        media_file = _seed_media(tmp_path)
        seen = []

        def spy(self, bundle, server, item_id):
            seen.append(bundle.trust_server_hash)
            return [tmp_path / "out" / "Foo.bif"]

        with patch.object(EmbyBifAdapter, "compute_output_paths", autospec=True, side_effect=spy):
            process_canonical_path(
                canonical_path=str(media_file),
                registry=registry,
                config=mock_config_for_processing,
                check_only=True,
                source=source,
            )
        assert seen
        assert set(seen) == {expected}
