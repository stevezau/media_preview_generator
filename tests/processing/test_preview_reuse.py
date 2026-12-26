"""When a current preview is kept or reused, and when it is made again."""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import requests
from loguru import logger

from media_preview_generator.output.bif_reader import read_bif_metadata
from media_preview_generator.processing.frame_cache import get_frame_cache, reset_frame_cache
from media_preview_generator.processing.multi_server import process_canonical_path
from media_preview_generator.processing.publish_results import MultiServerStatus, PublisherStatus
from media_preview_generator.servers import (
    Library,
    PlexServer,
    ServerRegistry,
    ServerType,
)
from tests.conftest import write_bif
from tests.helpers.generate_images import generate_images_result
from tests.helpers.multi_server import plex_config_folder
from tests.helpers.multi_server import populate_frames as _populate_frames
from tests.helpers.multi_server import seed_canonical_file as _seed_canonical_file
from tests.helpers.multi_server import server_config as _server_config
from tests.helpers.process_file import _fake_extract


class TestCrossServerBifReuse:
    """When one publisher already has a fresh BIF for an unchanged
    source file, unpack it and feed the frames to a sibling publisher
    instead of running FFmpeg again. The user's ask: "if all servers
    selected and one has BIF files we reuse that for the others
    regardless of when it was created, as long as the files are the same."
    """

    @pytest.fixture(autouse=True)
    def _five_second_interval(self, set_frame_interval):
        set_frame_interval(5)

    def test_emby_existing_bif_feeds_jellyfin_without_running_ffmpeg(self, mock_config, tmp_path, set_frame_interval):
        """Two publishers: Emby has a fresh BIF, Jellyfin doesn't have a
        manifest. The BIF reuse helper must unpack Emby's BIF for the
        Jellyfin publish so generate_images is NEVER called.
        """
        media_dir = tmp_path / "data" / "movies" / "Reuse (2024)"
        media_file = _seed_canonical_file(media_dir, name="Reuse (2024).mkv")
        media_root = str(tmp_path / "data" / "movies")

        # Pre-existing Emby sidecar BIF — naming matches the Emby adapter's
        # convention "{stem}-{width}-{frame_interval}.bif". Frames are
        # real Pillow-encoded JPEGs because the downstream Jellyfin
        # trickplay adapter pipes the unpacked frames through Pillow;
        # synthetic "\xff\xd8\xff…" bytes have the JPEG magic but won't
        # decode and trip the trickplay publish step.
        existing_bif = media_dir / "Reuse (2024)-320-10.bif"
        from io import BytesIO

        from PIL import Image

        real_frames: list[bytes] = []
        for _ in range(6):
            buf = BytesIO()
            Image.new("RGB", (320, 180), (10, 20, 30)).save(buf, "JPEG", quality=70)
            real_frames.append(buf.getvalue())
        write_bif(existing_bif, jpegs=real_frames)
        mock_config.thumbnail_interval = 10
        set_frame_interval(10)
        # Force the source mtime to NOT be newer than the BIF; otherwise
        # outputs_fresh_for_source can return False on systems where
        # _seed_canonical_file's touch happens after our BIF write.
        bif_mtime = existing_bif.stat().st_mtime
        os.utime(media_file, (bif_mtime - 1, bif_mtime - 1))
        from media_preview_generator.output.journal import write_meta

        write_meta([existing_bif], str(media_file), publisher="emby_sidecar")

        registry = ServerRegistry.from_settings(
            [
                _server_config(
                    server_id="emby-1",
                    server_type=ServerType.EMBY,
                    libraries=[Library(id="1", name="Movies", remote_paths=(media_root,), enabled=True)],
                    output={"adapter": "emby_sidecar"},
                ),
                _server_config(
                    server_id="jelly-1",
                    server_type=ServerType.JELLYFIN,
                    libraries=[Library(id="9", name="Movies", remote_paths=(media_root,), enabled=True)],
                    output={"adapter": "jellyfin_trickplay"},
                ),
            ],
        )
        registry.get("jelly-1")._media_preview_bridge_installed = False

        with patch(
            "media_preview_generator.processing.preview_frames.generate_images",
        ) as gen:
            result = process_canonical_path(
                canonical_path=str(media_file),
                registry=registry,
                config=mock_config,
                item_id_by_server={"jelly-1": "jf-item-id"},
            )

        # The headline assertion: FFmpeg never ran. All frames came from
        # unpacking Emby's pre-existing BIF.
        assert gen.call_count == 0, (
            f"BIF reuse must skip FFmpeg entirely when a sibling publisher already has a fresh BIF — "
            f"generate_images was called {gen.call_count} time(s)"
        )
        # And the Jellyfin trickplay published successfully off the
        # reused frames.
        assert result.status is MultiServerStatus.PUBLISHED
        statuses = {p.server_id: p.status for p in result.publishers}
        assert statuses["jelly-1"] is PublisherStatus.PUBLISHED
        # Emby's output is already on disk and Emby is never asked for an item id, so there is nothing a retry could
        # register: the path-based /Library/Media/Updated nudge runs on every dispatch.
        assert statuses["emby-1"] is PublisherStatus.SKIPPED_OUTPUT_EXISTS

    def test_single_publisher_does_not_attempt_bif_reuse(self, mock_config, tmp_path):
        """With only one owning publisher there's nobody to share a BIF with, so it isn't looked for."""
        media_dir = tmp_path / "data" / "movies"
        media_file = _seed_canonical_file(media_dir, name="Solo (2024).mkv")
        registry = ServerRegistry.from_settings(
            [
                _server_config(
                    server_id="emby-1",
                    server_type=ServerType.EMBY,
                    libraries=[Library(id="1", name="Movies", remote_paths=(str(media_dir),), enabled=True)],
                    output={"adapter": "emby_sidecar"},
                ),
            ],
        )

        with (
            patch("media_preview_generator.processing.preview_frames.generate_images", side_effect=_fake_extract(4)),
            patch("media_preview_generator.processing.preview_publish.try_reuse_existing_bif", return_value=0) as reuse,
        ):
            process_canonical_path(
                canonical_path=str(media_file),
                registry=registry,
                config=mock_config,
            )

        reuse.assert_not_called()

    _DURATION_S = 100

    def _dispatch_plex_bif_to_emby_at_5s(
        self,
        mock_config,
        tmp_path: Path,
        *,
        plex_bif_interval_ms: int,
        truncate_plex_bif_to: int | None = None,
        header_interval_ms: int | None = None,
        timestamp_step: int = 1,
        slot_leftovers: int = 0,
        stale_emby_sidecar: bool = False,
        pin: str | None = None,
    ):
        """Plex already has an ``index-sd.bif`` made at ``plex_bif_interval_ms``; Emby at 5 s has no output yet.

        Plex's bundle path doesn't encode the interval, so the BIF still looks fresh after an interval change.
        ``truncate_plex_bif_to`` cuts the Plex BIF to that many bytes, as a partial write would.
        ``slot_leftovers`` frames sit in the file's frame-cache slot with no cache entry, named as FFmpeg writes them.
        ``stale_emby_sidecar`` puts an Emby preview beside the video, noted for the file before its modified time moved.
        ``pin`` limits the job to that server, as a job Emby or Jellyfin started is.

        Returns:
            ``(result, emby_bif_path, generate_images_calls)``.
        """
        from io import BytesIO

        from PIL import Image

        mock_config.thumbnail_interval = 5
        media_root = tmp_path / "data" / "movies"
        media_file = _seed_canonical_file(media_root / "Test (2024)")
        buf = BytesIO()
        Image.new("RGB", (320, 180), (10, 20, 30)).save(buf, "JPEG", quality=70)
        plex_bif = tmp_path / "plexcfg" / "index-sd.bif"
        plex_bif.parent.mkdir(parents=True)
        frames_in_plex_bif = self._DURATION_S * 1000 // plex_bif_interval_ms
        # 0, 1, 2… as this app numbers them; another writer counts seconds (``timestamp_step``) under a header of 0.
        write_bif(
            plex_bif,
            jpegs=[buf.getvalue()] * frames_in_plex_bif,
            multiplier_ms=plex_bif_interval_ms if header_interval_ms is None else header_interval_ms,
            timestamps=[i * timestamp_step for i in range(frames_in_plex_bif)],
        )
        if truncate_plex_bif_to is not None:
            plex_bif.write_bytes(plex_bif.read_bytes()[:truncate_plex_bif_to])
        if slot_leftovers:
            slot = get_frame_cache(base_dir=str(tmp_path / "tmp" / "frame_cache")).frame_dir_for(str(media_file))
            slot.mkdir(parents=True)
            for i in range(1, slot_leftovers + 1):
                (slot / f"img-{i:06d}.jpg").write_bytes(buf.getvalue())
        library = Library(id="1", name="Movies", remote_paths=(str(media_root),), enabled=True)
        registry = ServerRegistry.from_settings(
            [
                _server_config(
                    server_id="plex-1",
                    server_type=ServerType.PLEX,
                    libraries=[library],
                    output={
                        "adapter": "plex_bundle",
                        "plex_config_folder": str(tmp_path / "plexcfg"),
                    },
                ),
                _server_config(
                    server_id="emby-1",
                    server_type=ServerType.EMBY,
                    libraries=[library],
                    output={"adapter": "emby_sidecar"},
                ),
            ],
        )

        if stale_emby_sidecar:
            from media_preview_generator.output.journal import write_meta

            sidecar = media_file.parent / "Test (2024)-320-5.bif"
            sidecar.write_bytes(b"old preview")
            write_meta([sidecar], str(media_file), publisher="emby_sidecar")
            st = media_file.stat()
            os.utime(media_file, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))

        calls: list[dict] = []

        def fake_generate_images(video_file, output_folder, gpu, gpu_device_path, config, *args, **kwargs):
            calls.append({"video_file": video_file, "interval": config.thumbnail_interval})
            count = self._DURATION_S // config.thumbnail_interval
            _populate_frames(output_folder, count=count)
            return generate_images_result(count)

        with (
            patch(
                "media_preview_generator.output.plex_bundle.PlexBundleAdapter.compute_output_paths",
                return_value=[plex_bif],
            ),
            patch(
                "media_preview_generator.processing.preview_frames.generate_images",
                side_effect=fake_generate_images,
            ),
        ):
            result = process_canonical_path(
                canonical_path=str(media_file),
                registry=registry,
                config=mock_config,
                item_id_by_server={"plex-1": "123", "emby-1": "e1"},
                server_id_filter=pin,
            )
        return result, media_file.parent / "Test (2024)-320-5.bif", calls

    def test_sibling_bif_is_reused_when_interval_matches(self, mock_config, tmp_path):
        result, emby_bif, calls = self._dispatch_plex_bif_to_emby_at_5s(
            mock_config, tmp_path, plex_bif_interval_ms=5000
        )

        assert calls == []
        sources = {p.server_id: p.frame_source for p in result.publishers}
        assert sources["emby-1"] == "cache_hit"
        meta = read_bif_metadata(str(emby_bif))
        assert (meta.frame_count, meta.frame_interval_ms) == (20, 5000)
        # The unpacked frames enter the cache stamped with the settings they were checked against.
        canonical_path = str(tmp_path / "data" / "movies" / "Test (2024)" / "Test (2024).mkv")
        assert get_frame_cache().get(canonical_path, extraction_key=(5, 4, "hable")) is not None

    def test_job_limited_to_emby_reuses_plex_bif(self, mock_config, tmp_path):
        """A job Emby started publishes to Emby only, but still borrows Plex's preview of the same file."""
        result, emby_bif, calls = self._dispatch_plex_bif_to_emby_at_5s(
            mock_config, tmp_path, plex_bif_interval_ms=5000, pin="emby-1"
        )

        assert calls == [], "FFmpeg ran although Plex already had a preview of this file at the current interval"
        assert [(p.server_id, p.frame_source) for p in result.publishers] == [("emby-1", "cache_hit")]
        meta = read_bif_metadata(str(emby_bif))
        assert (meta.frame_count, meta.frame_interval_ms) == (20, 5000)

    def test_job_limited_to_emby_extracts_when_plex_bif_interval_differs(self, mock_config, tmp_path):
        """Borrowing for a single-server job keeps the interval check: a 10 s Plex BIF never feeds a 5 s Emby one."""
        result, emby_bif, calls = self._dispatch_plex_bif_to_emby_at_5s(
            mock_config, tmp_path, plex_bif_interval_ms=10_000, pin="emby-1"
        )

        assert len(calls) == 1
        assert [(p.server_id, p.frame_source) for p in result.publishers] == [("emby-1", "extracted")]

    def test_frames_left_in_the_slot_are_not_published_with_the_sibling_bif(self, mock_config, tmp_path):
        """A cancelled extraction, or the previous run of the app, leaves frames in the slot with no cache entry. The
        sibling BIF unpacked there must give Emby Plex's 20 frames, not those with the leftovers after them."""
        result, emby_bif, calls = self._dispatch_plex_bif_to_emby_at_5s(
            mock_config, tmp_path, plex_bif_interval_ms=5000, slot_leftovers=7
        )

        assert calls == []
        sources = {p.server_id: p.frame_source for p in result.publishers}
        assert sources["emby-1"] == "cache_hit"
        meta = read_bif_metadata(str(emby_bif))
        assert (meta.frame_count, meta.frame_interval_ms) == (20, 5000)

    def test_sibling_bif_is_skipped_when_interval_differs(self, mock_config, tmp_path):
        """A Plex BIF written at 10 s before the user switched to 5 s must not feed Emby's 5 s BIF."""
        result, emby_bif, calls = self._dispatch_plex_bif_to_emby_at_5s(
            mock_config, tmp_path, plex_bif_interval_ms=10_000
        )

        canonical_path = str(tmp_path / "data" / "movies" / "Test (2024)" / "Test (2024).mkv")
        assert calls == [{"video_file": canonical_path, "interval": 5}]
        sources = {p.server_id: p.frame_source for p in result.publishers}
        assert sources["emby-1"] == "extracted"
        meta = read_bif_metadata(str(emby_bif))
        assert (meta.frame_count, meta.frame_interval_ms) == (20, 5000), (
            f"Emby's 5 s BIF holds {meta.frame_count} frames; 10 means the 10 s Plex BIF was unpacked into it"
        )

    def test_sibling_bif_another_writer_made_is_never_reused(self, mock_config, tmp_path):
        """A BIF with 0 in its header and seconds in its index (another writer, width and quality unknown) is read as
        a frame every 5 s by the Inspector, but frame reuse goes by the header field this app writes, so it's
        skipped."""
        result, emby_bif, calls = self._dispatch_plex_bif_to_emby_at_5s(
            mock_config, tmp_path, plex_bif_interval_ms=5000, header_interval_ms=0, timestamp_step=5
        )

        plex_bif = tmp_path / "plexcfg" / "index-sd.bif"
        assert read_bif_metadata(str(plex_bif)).frame_interval_ms == 5000
        canonical_path = str(tmp_path / "data" / "movies" / "Test (2024)" / "Test (2024).mkv")
        assert calls == [{"video_file": canonical_path, "interval": 5}]
        sources = {p.server_id: p.frame_source for p in result.publishers}
        assert sources["emby-1"] == "extracted"

    def test_sibling_bif_is_skipped_when_header_unreadable(self, mock_config, tmp_path):
        """A Plex BIF cut off inside its header can't prove its interval, so Emby gets freshly extracted frames."""
        warnings: list[str] = []
        handler_id = logger.add(warnings.append, level="WARNING", format="{message}")
        try:
            result, emby_bif, calls = self._dispatch_plex_bif_to_emby_at_5s(
                mock_config, tmp_path, plex_bif_interval_ms=5000, truncate_plex_bif_to=12
            )
        finally:
            logger.remove(handler_id)

        canonical_path = str(tmp_path / "data" / "movies" / "Test (2024)" / "Test (2024).mkv")
        assert calls == [{"video_file": canonical_path, "interval": 5}]
        sources = {p.server_id: p.frame_source for p in result.publishers}
        assert sources["emby-1"] == "extracted"
        meta = read_bif_metadata(str(emby_bif))
        assert (meta.frame_count, meta.frame_interval_ms) == (20, 5000)
        plex_bif = str(tmp_path / "plexcfg" / "index-sd.bif")
        assert any(f"Couldn't read the preview file {plex_bif}" in w for w in warnings), warnings

    def test_skip_line_names_the_frame_spacing_when_another_program_made_the_bif(self, mock_config, tmp_path):
        """A Plex-made BIF has 0 in its header: the line names the spacing its index shows, not "every 0 ms"."""
        lines: list[str] = []
        handler_id = logger.add(lines.append, level="INFO", format="{message}")
        try:
            self._dispatch_plex_bif_to_emby_at_5s(
                mock_config, tmp_path, plex_bif_interval_ms=2000, header_interval_ms=0, timestamp_step=2
            )
        finally:
            logger.remove(handler_id)

        skip = [line for line in lines if line.startswith("Not reusing ")]
        assert len(skip) == 1, lines
        assert "another program made it" in skip[0] and "a frame every 2000 ms" in skip[0], skip
        assert "every 0 ms" not in skip[0]

    def test_skip_line_names_both_intervals_when_this_app_made_the_bif(self, mock_config, tmp_path):
        lines: list[str] = []
        handler_id = logger.add(lines.append, level="INFO", format="{message}")
        try:
            self._dispatch_plex_bif_to_emby_at_5s(mock_config, tmp_path, plex_bif_interval_ms=10000)
        finally:
            logger.remove(handler_id)

        skip = [line for line in lines if line.startswith("Not reusing ")]
        assert len(skip) == 1, lines
        assert "it has a frame every 10000 ms, but the current setting is every 5000 ms" in skip[0], skip

    @pytest.mark.parametrize("stale_emby_sidecar", [False, True])
    def test_log_says_why_a_server_needs_a_new_preview(self, mock_config, tmp_path, stale_emby_sidecar):
        """A remade preview's log line says whether it was missing (naming the file) or out of date (naming how the
        video changed). Plex's preview is current in both cases, so only Emby is named."""
        lines: list[str] = []
        handler_id = logger.add(lines.append, level="INFO", format="{message}")
        try:
            self._dispatch_plex_bif_to_emby_at_5s(
                mock_config, tmp_path, plex_bif_interval_ms=5000, stale_emby_sidecar=stale_emby_sidecar
            )
        finally:
            logger.remove(handler_id)

        media_file = tmp_path / "data" / "movies" / "Test (2024)" / "Test (2024).mkv"
        if stale_emby_sidecar:
            mtime = media_file.stat().st_mtime_ns // 1_000_000_000
            moved = [datetime.fromtimestamp(seconds).strftime("%Y-%m-%d %H:%M:%S") for seconds in (mtime - 5, mtime)]
            reason = f"emby-1 has a preview from before this file changed (modified {moved[0]} → {moved[1]})"
        else:
            reason = (
                f"emby-1 has no preview for this file yet (nothing at {media_file.parent / 'Test (2024)-320-5.bif'})"
            )
        why = [line.rstrip("\n") for line in lines if line.startswith("Needs a new preview:")]
        assert why == [f"Needs a new preview: {media_file}. {reason}"], lines


class TestSkipIfExists:
    def test_skips_publisher_when_output_already_present(self, mock_config, tmp_path):
        media_dir = tmp_path / "data" / "movies"
        media_file = _seed_canonical_file(media_dir)
        existing_sidecar = media_dir / "Test (2024)-320-10.bif"
        existing_sidecar.write_bytes(b"already here")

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
            side_effect=_fake_extract(3),
        ):
            result = process_canonical_path(
                canonical_path=str(media_file),
                registry=registry,
                config=mock_config,
            )

        assert result.publishers[0].status is PublisherStatus.SKIPPED_OUTPUT_EXISTS
        # Existing file untouched — content unchanged.
        assert existing_sidecar.read_bytes() == b"already here"
        # Frame provenance: the all-fresh short-circuit means FFmpeg never
        # ran for this publisher. The badge in the Job UI relies on this
        # being "output_existed" rather than the default "extracted".
        assert result.publishers[0].frame_source == "output_existed"

    def test_regenerate_overrides_skip(self, mock_config, tmp_path):
        media_dir = tmp_path / "data" / "movies"
        media_file = _seed_canonical_file(media_dir)
        existing_sidecar = media_dir / "Test (2024)-320-10.bif"
        existing_sidecar.write_bytes(b"placeholder")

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
            side_effect=_fake_extract(3),
        ):
            result = process_canonical_path(
                canonical_path=str(media_file),
                registry=registry,
                config=mock_config,
                regenerate=True,
            )

        assert result.publishers[0].status is PublisherStatus.PUBLISHED
        assert result.publishers[0].frame_source == "extracted"
        assert existing_sidecar.read_bytes() != b"placeholder"

    def test_regenerate_can_be_limited_to_one_server(self, mock_config, tmp_path):
        from media_preview_generator.servers.jellyfin import JellyfinServer

        folder = tmp_path / "movies"
        media_file = _seed_canonical_file(folder)
        configs = [
            _server_config(
                server_id=server_id,
                server_type=server_type,
                libraries=[Library(id="1", name="Movies", remote_paths=(str(folder),), enabled=True)],
            )
            for server_id, server_type in (("emby-1", ServerType.EMBY), ("jf-2", ServerType.JELLYFIN))
        ]
        kept = folder / "Test (2024)-320-10.bif"
        kept.write_bytes(b"placeholder")
        redone = folder / "Test (2024).trickplay" / "320 - 10x10" / "0.jpg"
        redone.parent.mkdir(parents=True)
        redone.write_bytes(b"placeholder")

        with (
            patch(
                "media_preview_generator.processing.preview_frames.generate_images",
                side_effect=_fake_extract(3),
            ),
            patch.object(JellyfinServer, "_request", return_value=MagicMock(status_code=204, text="")),
        ):
            process_canonical_path(
                canonical_path=str(media_file),
                registry=ServerRegistry.from_settings(configs),
                config=mock_config,
                regenerate=frozenset({"jf-2"}),
            )

        assert kept.read_bytes() == b"placeholder"
        assert redone.read_bytes() != b"placeholder"


class TestCopiesSharingOnePlexBundle:
    """Two byte-identical files that Plex gives the same part hash — so one
    bundle and one ``index-sd.bif`` between them, as Plex itself lays it out.

    The bundle path is the content hash, so the first copy builds it and every later scan skips both; a per-source
    fingerprint on the shared BIF would have each copy rebuild it in turn.
    """

    _HASH = "7bd4b8cfed7b096007252de23fe3b71150b1c3af"

    def _scan(self, mock_config, registry, paths: list[Path], generated: list[str]) -> list:
        def fake_generate_images(video_file, output_folder, *args, **kwargs):
            generated.append(video_file)
            _populate_frames(output_folder, count=3, real_images=False)
            return generate_images_result(3)

        parts = [(self._HASH, str(p)) for p in paths]
        results = []
        with (
            patch.object(PlexServer, "get_bundle_metadata", return_value=parts) as tree,
            patch.object(PlexServer, "trigger_refresh"),
            patch(
                "media_preview_generator.processing.preview_frames.generate_images",
                side_effect=fake_generate_images,
            ),
        ):
            for path in paths:
                reset_frame_cache()
                results.append(
                    process_canonical_path(
                        canonical_path=str(path),
                        registry=registry,
                        config=mock_config,
                        item_id_by_server={"plex-1": "689756"},
                    )
                )
        tree.assert_not_called()
        return results

    def test_copies_are_not_regenerated_when_both_have_published(self, mock_config, tmp_path):
        media_dir = tmp_path / "data" / "Sports" / "Event (2026-09-12) E94"
        original = _seed_canonical_file(media_dir, name="Event - S2026E94.mkv")
        os.utime(original, (1_789_284_991, 1_789_284_991))
        copy = media_dir / "Event - S2026E94 - pt2.mkv"
        copy.write_bytes(original.read_bytes())
        os.utime(copy, (1_789_279_158, 1_789_279_158))
        plex_config = plex_config_folder(tmp_path / "plexcfg")
        registry = ServerRegistry.from_settings(
            [
                _server_config(
                    server_id="plex-1",
                    server_type=ServerType.PLEX,
                    libraries=[Library(id="12", name="Sports", remote_paths=(str(tmp_path / "data"),), enabled=True)],
                    output={"adapter": "plex_bundle", "plex_config_folder": str(plex_config)},
                )
            ],
        )
        from media_preview_generator.output.plex_hash import calculate_plex_hash

        local_hash = calculate_plex_hash(str(original))
        assert calculate_plex_hash(str(copy)) == local_hash
        shared_bif = (
            plex_config / "Media/localhost" / local_hash[0] / f"{local_hash[1:]}.bundle/Contents/Indexes/index-sd.bif"
        )

        first_night: list[str] = []
        results = self._scan(mock_config, registry, [copy, original], first_night)
        assert [r.publishers[0].output_paths for r in results] == [[shared_bif], [shared_bif]]
        assert first_night == [str(copy)], "the second copy found the bundle the first one built"
        assert [r.publishers[0].status for r in results] == [
            PublisherStatus.PUBLISHED,
            PublisherStatus.SKIPPED_OUTPUT_EXISTS,
        ]
        assert not list(shared_bif.parent.glob("*.meta")), "a Plex bundle carries no note"

        second_night: list[str] = []
        results = self._scan(mock_config, registry, [copy, original], second_night)
        assert second_night == [], "a copy rebuilt the BIF it shares with the other copy"
        assert [r.publishers[0].status for r in results] == [PublisherStatus.SKIPPED_OUTPUT_EXISTS] * 2
        assert read_bif_metadata(str(shared_bif)).frame_count == 3


class TestPlexBundleNeedsNoNote:
    """A Plex bundle's path is a hash of the file's content, so it is current wherever it exists; Emby and Jellyfin
    outputs still need a note recording the source they were made from."""

    @staticmethod
    def _plex_server():
        server = MagicMock()
        server.type = ServerType.PLEX
        server.id = "plex-1"
        server.name = "Plex"
        server.looks_up_item_id.return_value = False
        return server

    @staticmethod
    def _bundle(media_file: Path, frame_dir: Path, **kwargs):
        from media_preview_generator.output import BifBundle

        _populate_frames(frame_dir, count=3, real_images=False)
        return BifBundle(canonical_path=str(media_file), frame_dir=frame_dir, **kwargs)

    @pytest.mark.parametrize(
        ("adapter_name", "expected_after_replacement"), [("plex", True), ("emby", False)], ids=["plex", "emby"]
    )
    def test_only_the_plex_bundle_is_fresh_without_a_matching_note(
        self, tmp_path, adapter_name, expected_after_replacement
    ):
        from media_preview_generator.output import EmbyBifAdapter, PlexBundleAdapter
        from media_preview_generator.output.journal import write_meta
        from media_preview_generator.processing.preview_sources import outputs_fresh

        media_file = _seed_canonical_file(tmp_path / "media")
        adapter = PlexBundleAdapter(str(tmp_path / "plexcfg"), 10) if adapter_name == "plex" else EmbyBifAdapter()
        output = tmp_path / "out.bif"
        output.write_bytes(b"bif")
        write_meta([output], str(media_file))
        media_file.write_bytes(b"a different, longer replacement")

        assert outputs_fresh(adapter, [output], str(media_file)) is expected_after_replacement
        output.write_bytes(b"")
        assert outputs_fresh(adapter, [output], str(media_file)) is False
        assert outputs_fresh(adapter, [], str(media_file)) is False

    def test_publishing_a_bundle_writes_no_note_and_removes_one_an_older_version_left(self, tmp_path):
        from media_preview_generator.output import PlexBundleAdapter
        from media_preview_generator.output.journal import meta_path_for
        from media_preview_generator.processing.publish_server import publish_one

        media_file = _seed_canonical_file(tmp_path / "media")
        adapter = PlexBundleAdapter(str(plex_config_folder(tmp_path / "plexcfg")), 10)
        bundle = self._bundle(media_file, tmp_path / "frames")
        (output,) = adapter.compute_output_paths(bundle, None, None)
        output.parent.mkdir(parents=True)
        meta_path_for(output).write_text("{}")

        result = publish_one(self._plex_server(), adapter, bundle, "42", skip_if_exists=False)

        assert result.status is PublisherStatus.PUBLISHED
        assert output.stat().st_size > 0
        assert not meta_path_for(output).exists()

    @pytest.mark.parametrize("existing", [False, True], ids=["new", "replaced"])
    def test_replacing_a_plex_preview_warns_that_plex_may_need_a_restart(self, tmp_path, loguru_caplog, existing):
        """Plex keeps a viewed preview's frame layout in memory and never re-reads a rewritten file."""
        from media_preview_generator.output import PlexBundleAdapter
        from media_preview_generator.processing.publish_server import publish_one

        media_file = _seed_canonical_file(tmp_path / "media")
        adapter = PlexBundleAdapter(str(plex_config_folder(tmp_path / "plexcfg")), 10)
        bundle = self._bundle(media_file, tmp_path / "frames")
        (output,) = adapter.compute_output_paths(bundle, None, None)
        if existing:
            output.parent.mkdir(parents=True)
            output.write_bytes(b"old preview")

        result = publish_one(self._plex_server(), adapter, bundle, "42", skip_if_exists=False)

        assert result.status is PublisherStatus.PUBLISHED
        warned = [r for r in loguru_caplog.records if "until Plex restarts" in r.getMessage()]
        assert len(warned) == (1 if existing else 0)
        if existing:
            assert warned[0].levelname == "WARNING"

    @pytest.mark.parametrize("queued", [True, False], ids=["queued", "queue-full"])
    @pytest.mark.parametrize(("item_id", "unshown"), [("42", "42"), ("42", None), (None, "77"), (None, None)])
    def test_a_skipped_plex_bundle_asks_plex_to_analyze_only_when_it_shows_no_previews(
        self, tmp_path, loguru_caplog, item_id, unshown, queued
    ):
        """The per-publisher skip (another server still needs work) reads Plex's flag like the all-fresh path."""
        from media_preview_generator.output import PlexBundleAdapter
        from media_preview_generator.processing.publish_server import publish_one

        media_file = _seed_canonical_file(tmp_path / "media")
        adapter = PlexBundleAdapter(str(plex_config_folder(tmp_path / "plexcfg")), 10)
        bundle = self._bundle(media_file, tmp_path / "frames")
        (output,) = adapter.compute_output_paths(bundle, None, None)
        output.parent.mkdir(parents=True)
        output.write_bytes(b"existing preview")
        server = self._plex_server()
        type(server)._trigger_item_refresh = PlexServer._trigger_item_refresh
        server.unshown_item.return_value = unshown

        with (
            patch("media_preview_generator.processing.publish_server.plex_refresh_asked", return_value=False),
            patch(
                "media_preview_generator.processing.publish_server.enqueue_plex_refresh", return_value=queued
            ) as enqueue,
        ):
            result = publish_one(server, adapter, bundle, item_id, skip_if_exists=True)

        assert result.status is PublisherStatus.SKIPPED_OUTPUT_EXISTS
        assert output.read_bytes() == b"existing preview"
        server.unshown_item.assert_called_once_with(str(media_file), item_id)
        asked = [r for r in loguru_caplog.records if "asking it to re-read the file" in r.getMessage()]
        if unshown:
            enqueue.assert_called_once_with(server, str(media_file), unshown, library_id=None, quiet=True)
            assert len(asked) == (1 if queued else 0)
        else:
            enqueue.assert_not_called()
            assert not asked
        # Even when the queue is full: the chapters wait for the Analyze a later job sends.
        assert result.plex_refresh_requested is bool(unshown)

    def test_publishing_an_emby_bif_still_writes_its_note(self, tmp_path):
        from media_preview_generator.output import EmbyBifAdapter
        from media_preview_generator.output.journal import meta_path_for, outputs_fresh_for_source
        from media_preview_generator.processing.publish_server import publish_one

        media_file = _seed_canonical_file(tmp_path / "media")
        adapter = EmbyBifAdapter()
        bundle = self._bundle(media_file, tmp_path / "frames")
        (output,) = adapter.compute_output_paths(bundle, None, None)
        server = MagicMock()
        server.type = ServerType.EMBY

        result = publish_one(server, adapter, bundle, "e1", skip_if_exists=False)

        assert result.status is PublisherStatus.PUBLISHED
        assert meta_path_for(output).exists()
        assert outputs_fresh_for_source([output], str(media_file), require_source_fingerprint=True)


class TestBifReuseHashesTheFileItself:
    """Plex's stored hash is stale after a same-size replacement until Plex rescans, so a BIF is reused for another
    server only from the path the file's own content gives."""

    @staticmethod
    def _reuse(tmp_path, media_file: Path, server_hash: str):
        from media_preview_generator.output import BifBundle, PlexBundleAdapter
        from media_preview_generator.processing.preview_sources import try_reuse_existing_bif

        server = MagicMock()
        server.name = "Plex"
        server.get_bundle_parts.return_value = [(server_hash, str(media_file), media_file.stat().st_size)]
        adapter = PlexBundleAdapter(str(tmp_path / "plexcfg"), 10)

        def probe() -> BifBundle:
            return BifBundle(canonical_path=str(media_file), frame_dir=Path(os.devnull), trust_server_hash=True)

        recovered = try_reuse_existing_bif(
            [(server, adapter, "42")],
            str(media_file),
            str(tmp_path / "slot"),
            probe,
            lambda _server, hint: hint,
            frame_interval_ms=10_000,
        )
        return recovered, adapter

    def test_a_bif_at_the_hash_plex_still_stores_is_not_reused(self, tmp_path):
        from media_preview_generator.output.plex_hash import calculate_plex_hash

        media_file = _seed_canonical_file(tmp_path / "media")
        stale_hash = "ab" * 20
        assert stale_hash != calculate_plex_hash(str(media_file))
        from media_preview_generator.output import PlexBundleAdapter

        write_bif(PlexBundleAdapter.bundle_bif_path(str(tmp_path / "plexcfg"), stale_hash), frames=3)

        recovered, _ = self._reuse(tmp_path, media_file, stale_hash)

        assert recovered == 0

    def test_a_bif_at_the_files_own_hash_is_reused_with_no_note(self, tmp_path):
        from media_preview_generator.output import PlexBundleAdapter
        from media_preview_generator.output.plex_hash import calculate_plex_hash

        media_file = _seed_canonical_file(tmp_path / "media")
        own = calculate_plex_hash(str(media_file))
        bif = PlexBundleAdapter.bundle_bif_path(str(tmp_path / "plexcfg"), own)
        write_bif(bif, frames=3)
        assert not list(bif.parent.glob("*.meta"))

        recovered, _ = self._reuse(tmp_path, media_file, "ab" * 20)

        assert recovered == 3


class TestJellyfinDownWithCurrentPreviews:
    """A scan while Jellyfin is off or hung: files whose previews are current end as before, after one ping (S1)."""

    def test_a_current_preview_ends_skipped_after_one_ping(self, mock_config, tmp_path):
        from media_preview_generator.servers import JellyfinServer

        media_dir = tmp_path / "data" / "movies"
        media_file = _seed_canonical_file(media_dir)
        library = Library(id="1", name="Movies", remote_paths=(str(media_dir),), enabled=True)
        config = _server_config(server_id="jelly-1", server_type=ServerType.JELLYFIN, libraries=[library])

        def up(method, path, **kwargs):
            body = {"ok": True, "version": "1.0", "itemId": "item-1"}
            return MagicMock(status_code=204 if "Trickplay" in path else 200, json=MagicMock(return_value=body))

        def run(request):
            with (
                patch.object(JellyfinServer, "_request", side_effect=request) as sent,
                patch(
                    "media_preview_generator.processing.preview_frames.generate_images",
                    side_effect=_fake_extract(3),
                ),
            ):
                result = process_canonical_path(
                    canonical_path=str(media_file),
                    registry=ServerRegistry.from_settings([config]),
                    config=mock_config,
                )
            return result.publishers[0].status, [c.args[1] for c in sent.call_args_list]

        assert run(up)[0] is PublisherStatus.PUBLISHED

        status, sent = run(requests.ConnectionError("powered off"))

        assert status is PublisherStatus.SKIPPED_OUTPUT_EXISTS
        assert sent == ["/MediaPreviewBridge/Ping"]


def test_a_retry_regenerates_a_partly_failed_file_only_where_it_failed():
    from media_preview_generator.jobs.worker import resolve_per_item_regenerate
    from media_preview_generator.processing.types import ProcessableItem

    config = SimpleNamespace(
        regenerate_thumbnails=True,
        retry_owed={
            "/data/waiting.mkv": {"jelly-1": "published_pending_registration", "plex-1": "published_pending_chapters"},
            "/data/partly.mkv": {"emby-1": "failed", "jelly-1": "published_pending_registration"},
            "/data/done.mkv": {},
        },
    )
    decided = {
        name: resolve_per_item_regenerate(config, ProcessableItem(canonical_path=f"/data/{name}.mkv", server_id=""))
        for name in ("waiting", "partly", "done", "other")
    }

    assert decided == {"waiting": False, "partly": frozenset({"emby-1"}), "done": False, "other": True}
