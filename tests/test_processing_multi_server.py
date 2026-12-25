"""Tests for the multi-server processing entry point.

Verifies that:

- `process_canonical_path` resolves owning servers via the registry and
  fans out to each one's adapter,
- one FFmpeg pass feeds every publisher (frame extraction is mocked),
- per-publisher exceptions are captured into :class:`PublisherResult`
  rather than crashing the whole call,
- the "no owners" / "no frames" / "source missing" branches return
  the right :class:`MultiServerStatus`.
"""

from __future__ import annotations

import errno
import io
import os
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from loguru import logger
from PIL import Image

from media_preview_generator.bif_reader import read_bif_metadata
from media_preview_generator.logging_config import _app_sink_filter
from media_preview_generator.output import EmbyBifAdapter, JellyfinTrickplayAdapter
from media_preview_generator.plex_client import VIDEO_EXTENSIONS
from media_preview_generator.processing.frame_cache import get_frame_cache, reset_frame_cache
from media_preview_generator.processing.generator import (
    NO_DECODER_SUMMARY,
    CancellationError,
    CodecNotSupportedError,
)
from media_preview_generator.processing.multi_server import (
    _PUBLISHED_LIKE_STATUSES,
    MultiServerStatus,
    PublisherStatus,
    _adapter_for_server,
    process_canonical_path,
)
from media_preview_generator.servers import (
    Library,
    PlexServer,
    ServerConfig,
    ServerRegistry,
    ServerType,
)
from tests.conftest import CTIME_ONLY_CHANGES, SOURCE_CHANGES, change_ctime_only, change_source
from tests.helpers.multi_server import populate_frames as _populate_frames
from tests.helpers.multi_server import seed_canonical_file as _seed_canonical_file
from tests.helpers.multi_server import server_config as _server_config


@pytest.fixture(autouse=True)
def _reset_frame_cache_singleton():
    """Each test gets a fresh frame-cache singleton so the
    base_dir-conflict guard in :func:`get_frame_cache` doesn't fire
    across tests that use different ``tmp_path`` fixtures.
    """
    reset_frame_cache()
    yield
    reset_frame_cache()


@pytest.fixture
def mock_config_for_processing(mock_config, tmp_path):
    mock_config.working_tmp_folder = str(tmp_path / "tmp")
    return mock_config


class TestNoOwners:
    def test_returns_no_owners_when_no_server_covers_path(self, mock_config_for_processing):
        registry = ServerRegistry()
        result = process_canonical_path(
            canonical_path="/data/movies/Foo.mkv",
            registry=registry,
            config=mock_config_for_processing,
        )
        assert result.status is MultiServerStatus.NO_OWNERS
        assert result.publishers == []


class TestPerServerExcludePaths:
    """Per-server exclude_paths filtering — one server skips, others publish.

    The dispatcher consults each owning server's ``exclude_paths`` list
    before adding it to the publishers fan-out. A user can have very
    different exclusion rules per server (skip /Trailers/ on Jellyfin
    only, etc.).
    """

    def test_excluded_server_is_filtered_out(self, mock_config_for_processing, tmp_path):
        # Two servers both own the path; only one excludes it.
        media_dir = tmp_path / "movies" / "Trailer (2024)"
        media_file = _seed_canonical_file(media_dir)

        registry = ServerRegistry.from_settings(
            [
                _server_config(
                    server_id="emby-1",
                    server_type=ServerType.EMBY,
                    libraries=[Library(id="1", name="Movies", remote_paths=(str(tmp_path / "movies"),), enabled=True)],
                    exclude_paths=[{"value": str(media_file), "type": "path"}],
                ),
                _server_config(
                    server_id="jellyfin-1",
                    server_type=ServerType.JELLYFIN,
                    libraries=[Library(id="2", name="Movies", remote_paths=(str(tmp_path / "movies"),), enabled=True)],
                ),
            ],
        )

        def fake_generate_images(video_file, output_folder, *args, **kwargs):
            _populate_frames(output_folder, count=5)
            return (True, 5, "h264", 1.0, 30.0, None)

        with patch(
            "media_preview_generator.processing.multi_server.generate_images",
            side_effect=fake_generate_images,
        ):
            result = process_canonical_path(
                canonical_path=str(media_file),
                registry=registry,
                config=mock_config_for_processing,
            )
        # Emby was excluded; only Jellyfin should appear in the publishers list.
        published_server_ids = [p.server_id for p in result.publishers]
        assert "emby-1" not in published_server_ids
        assert "jellyfin-1" in published_server_ids

    def test_no_servers_remain_after_exclusion_returns_no_owners(self, mock_config_for_processing, tmp_path):
        media_file = tmp_path / "movies" / "OnlyExcluded.mkv"
        media_file.parent.mkdir(parents=True)
        media_file.write_bytes(b"fake")

        registry = ServerRegistry.from_settings(
            [
                _server_config(
                    server_id="emby-1",
                    server_type=ServerType.EMBY,
                    libraries=[Library(id="1", name="Movies", remote_paths=(str(tmp_path / "movies"),), enabled=True)],
                    exclude_paths=[{"value": str(media_file), "type": "path"}],
                ),
            ],
        )
        result = process_canonical_path(
            canonical_path=str(media_file),
            registry=registry,
            config=mock_config_for_processing,
        )
        # Every owning server excluded the path → no publishers, NO_OWNERS.
        assert result.status is MultiServerStatus.NO_OWNERS


class TestPublisherOrder:
    """The order servers are published in, logged in and tried for a preview to reuse is the configured one."""

    def test_matched_and_hinted_servers_come_in_configured_order(self, tmp_path):
        from media_preview_generator.processing.multi_server import _resolve_publishers

        holds_it = [Library(id="1", name="Movies", remote_paths=(str(tmp_path / "movies"),), enabled=True)]
        elsewhere = [Library(id="1", name="Movies", remote_paths=("/elsewhere",), enabled=True)]
        # Enough servers that a set's order can't match by luck; every other one is known only from the caller's hint.
        ids = [f"server-{n}" for n in range(12)]
        registry = ServerRegistry.from_settings(
            [
                _server_config(
                    server_id=server_id,
                    server_type=ServerType.EMBY if n % 3 else ServerType.JELLYFIN,
                    libraries=elsewhere if n % 2 else holds_it,
                )
                for n, server_id in enumerate(ids)
            ]
        )

        publishers = _resolve_publishers(
            str(tmp_path / "movies" / "Movie (2024)" / "Movie (2024).mkv"),
            registry,
            item_id_by_server={**{server_id: "7" for server_id in reversed(ids[1::2])}, "deleted-server": "9"},
        )

        assert [server.id for server, _adapter, _hint in publishers] == ids
        assert [hint for _server, _adapter, hint in publishers] == [None, "7"] * 6


class TestSiblingMountProbe:
    """When Plex's indexed path is stale (file moved to a sibling
    disk after a post-import script), probe the other configured local
    mounts before declaring the source missing.

    Plex returned /data_disk3/Sports/X.mkv but
    the file was actually at /data_disk/Sports/X.mkv. Without the probe,
    the dispatcher hit SKIPPED_FILE_NOT_FOUND and scheduled
    a retry that would have failed identically every time."""

    def test_finds_file_at_sibling_mount_when_canonical_stale(self, mock_config_for_processing, tmp_path):
        # Create file at /data_disk-equivalent (tmp_path / "live").
        live_dir = tmp_path / "live" / "Sports"
        live_dir.mkdir(parents=True)
        live_file = live_dir / "Wolves vs Sunderland.mkv"
        live_file.write_bytes(b"fake mkv")

        # Plex (stale) reports it at /data_disk3-equivalent (tmp_path / "stale").
        stale_path = str(tmp_path / "stale" / "Sports" / "Wolves vs Sunderland.mkv")

        cfg_dict = _server_config(
            server_id="plex-1",
            server_type=ServerType.PLEX,
            libraries=[
                Library(
                    id="1",
                    name="Sports",
                    remote_paths=(str(tmp_path / "live"), str(tmp_path / "stale")),
                    enabled=True,
                )
            ],
        )
        cfg_dict["path_mappings"] = [
            {"plex_prefix": str(tmp_path / "live"), "local_prefix": str(tmp_path / "live")},
            {"plex_prefix": str(tmp_path / "stale"), "local_prefix": str(tmp_path / "stale")},
        ]
        registry = ServerRegistry.from_settings([cfg_dict])
        result = process_canonical_path(
            canonical_path=stale_path,
            registry=registry,
            config=mock_config_for_processing,
        )
        # Probe rebound canonical_path to the live mount; result is NOT
        # SKIPPED_FILE_NOT_FOUND. Audit fix — previously asserted only
        # the negation, which would pass even if the rebound landed at a
        # WRONG path (different file with same basename, etc.). Also
        # assert the rebound canonical_path equals ``live_file`` so a
        # regression that picked the wrong sibling would fail.
        assert result.status is not MultiServerStatus.SKIPPED_FILE_NOT_FOUND, (
            "sibling-mount probe should have found the file at the live mount; "
            f"got status={result.status} message={result.message!r}"
        )
        assert result.canonical_path == str(live_file), (
            f"rebound to wrong path: expected {live_file!s}, got {result.canonical_path!r}"
        )

    def test_sibling_rebind_re_resolves_publishers_for_new_disk(self, mock_config_for_processing, tmp_path):
        """When ``_probe_sibling_mounts`` rebinds the
        canonical path to a different disk, the publisher list must be
        re-resolved. Otherwise publishers whose libraries cover the
        new disk (but not the original stale disk) silently never get
        a chance to publish.

        Reproducer setup:
        - Plex's library covers ``/stale/Movies`` only.
        - Emby's library covers ``/live/Movies`` only.
        - Webhook arrives with canonical ``/stale/Movies/X.mkv``.
        - File doesn't exist at /stale (stale path); sibling probe
          rebinds to ``/live/Movies/X.mkv`` (where it actually lives).
        - Plex was the original publisher; Emby owns /live but was
          missing from the publisher list.
        - After rebind we MUST add Emby (and drop Plex, since /live
          isn't in Plex's library).
        """
        # The file lives at /live/Movies/X.mkv only.
        live_dir = tmp_path / "live" / "Movies"
        live_dir.mkdir(parents=True)
        live_file = live_dir / "X (2024).mkv"
        live_file.write_bytes(b"fake mkv")

        stale_path = str(tmp_path / "stale" / "Movies" / "X (2024).mkv")

        # Plex covers /stale only. Emby covers /live only.
        plex_cfg = _server_config(
            server_id="plex-1",
            server_type=ServerType.PLEX,
            libraries=[Library(id="1", name="Movies", remote_paths=(str(tmp_path / "stale"),), enabled=True)],
        )
        plex_cfg["path_mappings"] = [
            {"plex_prefix": str(tmp_path / "stale"), "local_prefix": str(tmp_path / "stale")},
            # Sibling probe needs to know about /live to rebind.
            {"plex_prefix": str(tmp_path / "live"), "local_prefix": str(tmp_path / "live")},
        ]

        emby_cfg = _server_config(
            server_id="emby-1",
            server_type=ServerType.EMBY,
            libraries=[Library(id="11", name="Movies", remote_paths=(str(tmp_path / "live"),), enabled=True)],
        )

        registry = ServerRegistry.from_settings([plex_cfg, emby_cfg])

        # Mock generate_images so the publish actually goes through —
        # we want to assert the PUBLISHER LIST not the BIF content.
        def fake_generate_images(video_file, output_folder, *args, **kwargs):
            _populate_frames(output_folder, count=3)
            return (True, 3, "h264", 1.0, 30.0, None)

        with patch(
            "media_preview_generator.processing.multi_server.generate_images",
            side_effect=fake_generate_images,
        ):
            result = process_canonical_path(
                canonical_path=stale_path,
                registry=registry,
                config=mock_config_for_processing,
                schedule_retry_on_not_indexed=False,
            )

        # The rebound canonical_path is the live one.
        assert result.canonical_path == str(live_file)

        # The headline contract: Emby is now in the publisher list
        # (because its library covers the rebound /live path), and
        # Plex is NOT (because its library covers /stale only).
        # Without re-resolving owners for the rebound path the original publisher list (built from
        # /stale/Movies/X.mkv) would have only Plex, and Emby's
        # publish would be silently lost.
        publisher_ids = {p.server_id for p in result.publishers}
        assert "emby-1" in publisher_ids, (
            f"Emby owns the rebound /live path but was missing from publishers — "
            f"audit P3 regression. publisher_ids={publisher_ids!r}, "
            f"result.canonical_path={result.canonical_path!r}"
        )
        assert "plex-1" not in publisher_ids, (
            f"Plex's library covered /stale only — after rebind it shouldn't be "
            f"in publishers. publisher_ids={publisher_ids!r}"
        )

    def test_single_mount_falls_through_to_skipped(self, mock_config_for_processing, tmp_path):
        """No siblings to probe → behave exactly as without the probe."""
        registry = ServerRegistry.from_settings(
            [
                _server_config(
                    server_id="emby-1",
                    server_type=ServerType.EMBY,
                    libraries=[Library(id="1", name="Movies", remote_paths=("/data/movies",), enabled=True)],
                )
            ],
        )
        result = process_canonical_path(
            canonical_path="/data/movies/missing.mkv",
            registry=registry,
            config=mock_config_for_processing,
        )
        assert result.status is MultiServerStatus.SKIPPED_FILE_NOT_FOUND


class TestSourceMissing:
    def test_returns_skipped_file_not_found_when_source_file_missing(self, mock_config_for_processing, tmp_path):
        """Source-missing → SKIPPED_FILE_NOT_FOUND, NOT FAILED.

        Why this matters: the webhook retry path in
        job_runner.py triggers on outcome=='skipped_file_not_found'. If
        we return MultiServerStatus.FAILED instead, the file maps to
        outcome 'failed' and the retry never fires — even though
        "file missing on disk" right after a webhook is the EXACT
        case retry was built for (Sonarr/Radarr fire at download-start
        in many setups, so the file is mid-copy when we look).

        Two webhook paths, both resolved by Plex, both failing with
        "Source video file is missing on disk", used to fire zero retries.
        With this status the retry path engages instead.
        """
        registry = ServerRegistry.from_settings(
            [
                _server_config(
                    server_id="emby-1",
                    server_type=ServerType.EMBY,
                    libraries=[Library(id="1", name="Movies", remote_paths=("/data/movies",), enabled=True)],
                )
            ],
        )
        result = process_canonical_path(
            canonical_path="/data/movies/missing.mkv",
            registry=registry,
            config=mock_config_for_processing,
        )
        assert result.status is MultiServerStatus.SKIPPED_FILE_NOT_FOUND, (
            f"got {result.status} — webhook retry only fires on SKIPPED_FILE_NOT_FOUND; "
            "FAILED would silently disable retry for the most-common-retry case (mid-copy webhooks)"
        )
        assert "not found" in result.message.lower()

    def test_directory_path_reports_folder_not_missing_file(self, mock_config_for_processing, tmp_path, loguru_caplog):
        """A folder reaching the worker is reported as a folder, NOT as a
        missing file with a retry.

        Issue #266: folders are normally expanded into their video files in
        _run_webhook_paths_phase. A folder with no recognised video files
        survives that and lands here. Returning SKIPPED_FILE_NOT_FOUND would
        emit the misleading "missing on disk / wrong path mappings" message
        and retry forever — a folder never becomes a file. NO_FRAMES maps to
        a terminal 'failed' outcome (not the retryable not-found class).
        """
        media_root = tmp_path / "data" / "tv"
        empty_show = media_root / "Empty Show (2024)"
        empty_show.mkdir(parents=True)
        (empty_show / "readme.txt").write_text("")  # no video files

        registry = ServerRegistry.from_settings(
            [
                _server_config(
                    server_id="plex-1",
                    server_type=ServerType.PLEX,
                    libraries=[Library(id="1", name="TV", remote_paths=(str(media_root),), enabled=True)],
                )
            ],
        )
        result = process_canonical_path(
            canonical_path=str(empty_show),
            registry=registry,
            config=mock_config_for_processing,
        )
        assert result.status is MultiServerStatus.NO_FRAMES, (
            f"got {result.status} — a folder must not be classified as a retryable missing file"
        )
        assert "folder" in result.message.lower()
        warning = next(r.getMessage() for r in loguru_caplog.records if "folder with no video files" in r.getMessage())
        looked_for = warning.split("(looked for ", 1)[1].split(")", 1)[0].split(", ")
        assert sorted(looked_for) == sorted(VIDEO_EXTENSIONS), "the message must list what a folder job looks for"


def _video(path: Path, *, mtime: float | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"video")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def _emby_registry(
    library_root: Path,
    *,
    kind: str | None = None,
    path_mappings: list[dict] | None = None,
    remote_root: str | None = None,
):
    cfg = _server_config(
        server_id="emby-1",
        server_type=ServerType.EMBY,
        libraries=[Library(id="1", name="Library", remote_paths=(remote_root or str(library_root),), enabled=True)],
    )
    cfg["libraries"][0]["kind"] = kind
    if path_mappings:
        cfg["path_mappings"] = path_mappings
    return ServerRegistry.from_settings([cfg])


class TestSourceGoneFromDisk:
    """A webhook naming a file that a newer file has since replaced ends without a retry.

    Production: Sonarr re-imported an episode without its ``-CAKES`` group suffix a second after the
    first import and deleted the old file; Plex's webhook for the ``-CAKES`` path arrived 40 s later and the job
    retried for 16 minutes before failing on "check your path mappings". The replacement got its own preview from its
    own webhook.

    Only positive evidence ends the retry: another video of the same episode in the same folder (or, in a movie
    library, the one other feature in the movie's folder). Everything else keeps today's retryable
    ``SKIPPED_FILE_NOT_FOUND``: a missing or empty mount (a stale bind mount shows an empty underlay), a missing series,
    season or movie folder (a union filesystem that lost a disk looks exactly like a deletion), a folder with no
    replacement (possibly mid-copy), and anything the names can't settle.
    """

    @staticmethod
    def _run(canonical_path: Path | str, registry, config, *, check_only: bool = False):
        with patch("media_preview_generator.processing.multi_server.generate_images") as mock_ffmpeg:
            result = process_canonical_path(
                canonical_path=str(canonical_path),
                registry=registry,
                config=config,
                check_only=check_only,
            )
        mock_ffmpeg.assert_not_called()
        return result

    @staticmethod
    def _assert_retries(result, canonical_path: Path | str) -> None:
        assert result.status is MultiServerStatus.SKIPPED_FILE_NOT_FOUND
        assert result.message == f"Source file not found: {canonical_path}"
        assert result.publishers == []

    @staticmethod
    def _tv_root(tmp_path: Path) -> Path:
        root = tmp_path / "tv"
        _video(root / "Other Show (2019)" / "Season 01" / "Other Show (2019) - S01E01 - Pilot.mkv")
        return root

    @staticmethod
    def _movies_root(tmp_path: Path) -> Path:
        root = tmp_path / "movies"
        _video(root / "Kept Movie (2001)" / "Kept Movie (2001).mkv")
        return root

    @pytest.mark.parametrize("check_only", [False, True], ids=["processing", "checking-stage"])
    @pytest.mark.parametrize("kind", [None, "tvshows", "episode"], ids=["unknown-kind", "emby-tv", "plex-tv"])
    def test_episode_replaced_by_same_episode_file_is_source_gone(
        self, mock_config_for_processing, tmp_path, check_only, kind
    ):
        root = self._tv_root(tmp_path)
        season = root / "Slow Horses (2022)" / "Season 06"
        _video(season / "Slow Horses (2022) - S06E01 - Last Stop.mkv")
        _video(season / "Slow Horses (2022) - S06E02 - Old Scores.mkv")
        stale = season / "Slow Horses (2022) - S06E02 - Old Scores-CAKES.mkv"

        result = self._run(stale, _emby_registry(root, kind=kind), mock_config_for_processing, check_only=check_only)

        assert result.status is MultiServerStatus.SKIPPED_SOURCE_GONE
        assert result.status.value == "skipped_source_gone"
        assert result.message == "Skipped: replaced by a newer file (Slow Horses (2022) - S06E02 - Old Scores.mkv)"
        assert result.canonical_path == str(stale)
        assert result.publishers == []

    @pytest.mark.parametrize("extension", [".flv", ".m2ts", ".mpg", ".webm"])
    def test_a_replacement_of_any_video_format_is_named(self, mock_config_for_processing, tmp_path, extension):
        root = self._tv_root(tmp_path)
        season = root / "Slow Horses (2022)" / "Season 06"
        _video(season / f"Slow Horses (2022) - S06E02{extension}")
        stale = season / "Slow Horses (2022) - S06E02-CAKES.mkv"

        result = self._run(stale, _emby_registry(root), mock_config_for_processing)

        assert result.status is MultiServerStatus.SKIPPED_SOURCE_GONE
        assert result.message == f"Skipped: replaced by a newer file (Slow Horses (2022) - S06E02{extension})"

    def test_newest_of_several_same_episode_files_is_named(self, mock_config_for_processing, tmp_path):
        root = self._tv_root(tmp_path)
        season = root / "Show (2020)" / "Season 01"
        _video(season / "Show (2020) - S01E05 - A.mkv", mtime=1_000_000)
        _video(season / "Show (2020) - S01E05 - B.mkv", mtime=3_000_000)
        _video(season / "Show (2020) - S01E05 - C.mkv", mtime=2_000_000)
        stale = season / "Show (2020) - S01E05 - Old.mkv"

        result = self._run(stale, _emby_registry(root), mock_config_for_processing)

        assert result.status is MultiServerStatus.SKIPPED_SOURCE_GONE
        assert result.message == "Skipped: replaced by a newer file (Show (2020) - S01E05 - B.mkv)"

    @pytest.mark.parametrize("sep", ["-", ".", "_"])
    def test_date_named_episode_replaced_by_same_air_date_file_is_source_gone(
        self, mock_config_for_processing, tmp_path, sep
    ):
        root = self._tv_root(tmp_path)
        season = root / "Dateline NBC (1992)" / "Season 2026"
        date = sep.join(["2026", "10", "09"])
        _video(season / "Dateline NBC (1992) - 2026-10-08 - Other [WEBDL-1080p]-GRP.mkv")
        _video(season / f"Dateline NBC (1992) - {date} - Heartless [PCOK][WEBDL-1080p]-RAWR.mkv")
        stale = season / "Dateline NBC (1992) - 2026-10-09 - Heartless [WEBDL-1080p]-EDITH.mkv"

        result = self._run(stale, _emby_registry(root), mock_config_for_processing)

        assert result.status is MultiServerStatus.SKIPPED_SOURCE_GONE
        assert result.message == (
            f"Skipped: replaced by a newer file (Dateline NBC (1992) - {date} - Heartless [PCOK][WEBDL-1080p]-RAWR.mkv)"
        )

    def test_untitled_date_named_episode_replaced_by_the_one_video_of_that_date(
        self, mock_config_for_processing, tmp_path
    ):
        root = self._tv_root(tmp_path)
        season = root / "Daily Show" / "Season 2026"
        _video(season / "Daily Show - 2026-10-08-GRP.mkv")
        _video(season / "Daily Show - 2026-10-09 [WEBDL-1080p]-RAWR.mkv")
        stale = season / "Daily Show - 2026-10-09-EDITH.mkv"

        result = self._run(stale, _emby_registry(root), mock_config_for_processing)

        assert result.status is MultiServerStatus.SKIPPED_SOURCE_GONE
        assert result.message == "Skipped: replaced by a newer file (Daily Show - 2026-10-09 [WEBDL-1080p]-RAWR.mkv)"

    @pytest.mark.parametrize("kind", ["movies", "movie"], ids=["emby-movies", "plex-movie"])
    def test_movie_replaced_by_the_one_other_video_in_its_folder_is_source_gone(
        self, mock_config_for_processing, tmp_path, kind
    ):
        root = self._movies_root(tmp_path)
        folder = root / "Film (2021)"
        _video(folder / "Film (2021) - 2160p.mkv")
        _video(folder / "Film (2021)-trailer.mkv")
        (folder / "Film (2021) - 2160p.srt").write_text("subs")
        stale = folder / "Film (2021) - 1080p-GRP.mkv"

        result = self._run(stale, _emby_registry(root, kind=kind), mock_config_for_processing)

        assert result.status is MultiServerStatus.SKIPPED_SOURCE_GONE
        assert result.message == "Skipped: replaced by a newer file (Film (2021) - 2160p.mkv)"

    @pytest.mark.parametrize("kind", [None, "tvshows", "mixed"], ids=["unknown-kind", "tv", "mixed"])
    def test_one_other_video_outside_a_movie_library_still_retries(self, mock_config_for_processing, tmp_path, kind):
        """The one-other-video rule only holds in a movie library; elsewhere it could be the next episode."""
        root = self._movies_root(tmp_path)
        folder = root / "Film (2021)"
        _video(folder / "Film (2021) - 2160p.mkv")
        stale = folder / "Film (2021) - 1080p-GRP.mkv"

        self._assert_retries(self._run(stale, _emby_registry(root, kind=kind), mock_config_for_processing), stale)

    @pytest.mark.parametrize(
        ("on_disk", "in_webhook"),
        [
            ("Amélie (2001).mkv", "Amélie (2001).mkv"),
            ("amélie (2001).mkv", "Amélie (2001).mkv"),
        ],
        ids=["nfd-on-disk-nfc-in-webhook", "case-only"],
    )
    def test_same_name_spelled_differently_still_retries(
        self, mock_config_for_processing, tmp_path, on_disk, in_webhook
    ):
        """The file that's there is the webhook's own file under another spelling of its name, not a replacement."""
        root = self._movies_root(tmp_path)
        folder = root / "Amelie (2001)"
        _video(folder / on_disk)
        missing = folder / in_webhook

        self._assert_retries(
            self._run(missing, _emby_registry(root, kind="movies"), mock_config_for_processing), missing
        )

    @pytest.mark.parametrize(
        ("library", "kind", "on_disk", "missing"),
        [
            (
                "tv",
                None,
                ["NBA/Season 2026/NBA - 2026-10-09 - Knicks vs Heat.mkv"],
                "NBA/Season 2026/NBA - 2026-10-09 - Lakers vs Celtics.mkv",
            ),
            (
                "tv",
                None,
                [
                    "Daily Show/Season 2026/Daily Show - 2026-10-09 [WEBDL-1080p]-RAWR.mkv",
                    "Daily Show/Season 2026/Daily Show - 2026-10-09 [HDTV-720p]-GRP.mkv",
                ],
                "Daily Show/Season 2026/Daily Show - 2026-10-09-EDITH.mkv",
            ),
            (
                "tv",
                None,
                ["Dateline NBC (1992)/Season 2026/Dateline NBC (1992) - 2026-10-08 - Other-GRP.mkv"],
                "Dateline NBC (1992)/Season 2026/Dateline NBC (1992) - 2026-10-09 - Heartless-EDITH.mkv",
            ),
            (
                "movies",
                "movies",
                ["Film (2021)/Film (2021) - 2160p.mkv", "Film (2021)/Film (2021) - 720p.mkv"],
                "Film (2021)/Film (2021) - 1080p.mkv",
            ),
            (
                "movies",
                "movies",
                ["Film (2021)/Film (2021)-trailer.mkv"],  # the feature may still be copying in
                "Film (2021)/Film (2021).mkv",
            ),
            (
                "tv",
                "tvshows",
                ["Anime Show (2019)/Anime Show - 001.mkv"],  # no SxxEyy: 001 does not replace 002
                "Anime Show (2019)/Anime Show - 002.mkv",
            ),
            (
                "tv",
                None,
                ["Daily Show/Daily Show - 2026-09-23.mkv"],
                "Daily Show/Daily Show - 2026-09-24.mkv",
            ),
            (
                "tv",  # a union filesystem that lost a disk looks like a deleted series
                None,
                [],
                "Super Duper Bunny League (2022)/Season 01/Super Duper Bunny League - S01E03.mkv",
            ),
            ("movies", "movies", [], "Gone Movie (2020)/Gone Movie (2020) - 1080p.mkv"),
            (
                "tv",
                None,
                ["Slow Horses (2022)/Season 05/Slow Horses (2022) - S05E01.mkv"],
                "Slow Horses (2022)/Season 06/Slow Horses (2022) - S06E01.mkv",
            ),
            (
                "tv",  # no replacement in a folder that is still there: the file may be mid-copy
                None,
                [
                    "Slow Horses (2022)/Season 06/Slow Horses (2022) - S06E01 - Last Stop.mkv",
                    "Slow Horses (2022)/Season 06/Slow Horses (2022) - S06E03.mkv",
                ],
                "Slow Horses (2022)/Season 06/Slow Horses (2022) - S06E02 - Old Scores.mkv",
            ),
        ],
        ids=[
            "two-events-on-one-date",
            "untitled-date-with-two-videos",
            "date-with-only-a-shared-year",
            "movie-folder-with-two-other-videos",
            "movie-folder-with-only-an-extra",
            "anime-absolute-episode",
            "previous-day-of-a-daily-show",
            "series-folder-missing",
            "movie-folder-missing",
            "season-folder-missing",
            "folder-without-a-same-episode-file",
        ],
    )
    def test_without_positive_evidence_of_a_replacement_the_file_still_retries(
        self, mock_config_for_processing, tmp_path, library, kind, on_disk, missing
    ):
        root = self._tv_root(tmp_path) if library == "tv" else self._movies_root(tmp_path)
        for relative in on_disk:
            _video(root / relative)
        missing_path = root / missing

        result = self._run(missing_path, _emby_registry(root, kind=kind), mock_config_for_processing)

        self._assert_retries(result, missing_path)

    def test_path_with_dot_dot_still_retries(self, mock_config_for_processing, tmp_path):
        root = self._tv_root(tmp_path)
        season = root / "Slow Horses (2022)" / "Season 06"
        _video(season / "Slow Horses (2022) - S06E02 - Old Scores.mkv")
        stale = f"{season}/../Season 06/Slow Horses (2022) - S06E02 - Old Scores-CAKES.mkv"

        self._assert_retries(self._run(stale, _emby_registry(root), mock_config_for_processing), stale)

    def test_file_directly_in_the_library_folder_still_retries(self, mock_config_for_processing, tmp_path):
        root = tmp_path / "movies"
        _video(root / "Film (2021) - 2160p.mkv")
        missing = root / "Film (2021) - 1080p.mkv"

        self._assert_retries(
            self._run(missing, _emby_registry(root, kind="movies"), mock_config_for_processing), missing
        )

    def test_empty_mapped_mount_still_retries(self, mock_config_for_processing, tmp_path):
        """A stale bind mount shows an empty underlay: nothing looks there, so nothing may look gone."""
        mount = tmp_path / "data"
        mount.mkdir()
        registry = _emby_registry(
            mount / "tv",
            remote_root="/media/tv",
            path_mappings=[{"remote_prefix": "/media", "local_prefix": str(mount)}],
        )
        missing = (
            mount / "tv" / "Super Duper Bunny League (2022)" / "Season 01" / "Super Duper Bunny League - S01E03.mkv"
        )

        self._assert_retries(self._run(missing, registry, mock_config_for_processing), missing)

    def test_empty_library_folder_on_a_mapped_mount_still_retries(self, mock_config_for_processing, tmp_path):
        mount = tmp_path / "data"
        _video(mount / "movies" / "Kept Movie (2001)" / "Kept Movie (2001).mkv")
        (mount / "tv").mkdir()
        registry = _emby_registry(
            mount / "tv",
            remote_root="/media/tv",
            path_mappings=[{"remote_prefix": "/media", "local_prefix": str(mount)}],
        )
        missing = (
            mount / "tv" / "Super Duper Bunny League (2022)" / "Season 01" / "Super Duper Bunny League - S01E03.mkv"
        )

        self._assert_retries(self._run(missing, registry, mock_config_for_processing), missing)

    def test_missing_mount_root_still_retries(self, mock_config_for_processing, tmp_path):
        root = tmp_path / "not-mounted"
        missing = root / "Super Duper Bunny League (2022)" / "Season 01" / "Super Duper Bunny League - S01E03.mkv"

        self._assert_retries(self._run(missing, _emby_registry(root), mock_config_for_processing), missing)

    def _replaced_episode(self, tmp_path: Path) -> tuple[Path, Path]:
        root = self._tv_root(tmp_path)
        season = root / "Slow Horses (2022)" / "Season 06"
        _video(season / "Slow Horses (2022) - S06E02 - Old Scores.mkv")
        return root, season / "Slow Horses (2022) - S06E02 - Old Scores-CAKES.mkv"

    def test_no_library_folders_found_still_retries(self, mock_config_for_processing, tmp_path):
        root, stale = self._replaced_episode(tmp_path)
        registry = _emby_registry(root)

        with patch("media_preview_generator.processing.multi_server.disk_roots", return_value=()) as mock_roots:
            result = self._run(stale, registry, mock_config_for_processing)

        self._assert_retries(result, stale)
        assert mock_roots.call_args.args == (str(stale), registry.configs())

    def test_library_folders_unreadable_still_retries(self, mock_config_for_processing, tmp_path):
        root, stale = self._replaced_episode(tmp_path)

        with patch(
            "media_preview_generator.processing.multi_server.disk_roots", side_effect=RuntimeError("bad config")
        ):
            result = self._run(stale, _emby_registry(root), mock_config_for_processing)

        self._assert_retries(result, stale)


def _spanning_registry(disks: list[Path], *, folder: str = "TV Shows", kind: str | None = None, mapped: bool = True):
    """One Emby library whose folders sit on several disks, each disk its own path mapping (as a multi-disk install)."""
    cfg = _server_config(
        server_id="emby-1",
        server_type=ServerType.EMBY,
        libraries=[
            Library(id="1", name="Library", remote_paths=tuple(str(d / folder) for d in disks), enabled=True),
        ],
    )
    cfg["libraries"][0]["kind"] = kind
    if mapped:
        cfg["path_mappings"] = [{"remote_prefix": str(d), "local_prefix": str(d)} for d in disks]
    return ServerRegistry.from_settings([cfg])


class TestReplacementInNeighbouringFolders:
    """An import can land in the series folder instead of the season folder, or the reverse: one level is searched.

    Only reads: the search never goes above a library folder (the next folders there hold other shows).
    """

    _run = staticmethod(TestSourceGoneFromDisk._run)
    _assert_retries = staticmethod(TestSourceGoneFromDisk._assert_retries)

    @staticmethod
    def _tv_root(tmp_path: Path) -> Path:
        return TestSourceGoneFromDisk._tv_root(tmp_path)

    def test_replacement_in_a_season_subfolder_when_the_missing_file_was_in_the_series_root(self, tmp_path):
        from media_preview_generator.processing.multi_server import _replacement_video

        root = self._tv_root(tmp_path)
        show = root / "Show (2020)"
        _video(show / "Season 01" / "Show (2020) - S01E05 - New.mkv")

        found = _replacement_video(
            str(show / "Show (2020) - S01E05 - Old.mkv"), movie_library=False, library_roots=[str(root)]
        )

        assert found == "Show (2020) - S01E05 - New.mkv"

    def test_replacement_in_the_series_root_when_the_missing_file_was_in_a_season_folder(
        self, mock_config_for_processing, tmp_path
    ):
        root = self._tv_root(tmp_path)
        show = root / "Show (2020)"
        _video(show / "Season 01" / "Show (2020) - S01E01 - Other.mkv")
        _video(show / "Show (2020) - S01E05 - New.mkv")
        missing = show / "Season 01" / "Show (2020) - S01E05 - Old.mkv"

        result = self._run(missing, _emby_registry(root), mock_config_for_processing)

        assert result.status is MultiServerStatus.SKIPPED_SOURCE_GONE
        assert result.message == "Skipped: replaced by a newer file (Show (2020) - S01E05 - New.mkv)"

    def test_never_searches_above_a_library_folder(self, tmp_path):
        from media_preview_generator.processing.multi_server import _episode_search_folders, _replacement_video

        root = self._tv_root(tmp_path)
        # The season folder sits directly in the library folder: its parent is the library folder itself.
        _video(root / "Season 01" / "Show - S01E01 - Other.mkv")
        _video(root / "Show - S01E05 - Stranger.mkv")
        missing = root / "Season 01" / "Show - S01E05 - Old.mkv"

        assert _episode_search_folders(str(missing.parent), [str(root)]) == [str(missing.parent)]
        assert _replacement_video(str(missing), movie_library=False, library_roots=[str(root)]) is None
        # And a file directly in the library folder looks nowhere else, season folders below it included.
        assert _episode_search_folders(str(root), [str(root)]) == [str(root)]

    def test_an_extra_in_another_folder_is_not_a_replacement(self, tmp_path):
        from media_preview_generator.processing.multi_server import _replacement_video

        root = self._tv_root(tmp_path)
        show = root / "Show (2020)"
        _video(show / "Show (2020) - S01E05 - Old-sample.mkv")
        missing = show / "Season 01" / "Show (2020) - S01E05 - Old.mkv"
        missing.parent.mkdir(parents=True)

        assert _replacement_video(str(missing), movie_library=False, library_roots=[str(root)]) is None

    def test_a_dated_extra_in_another_folder_is_not_a_replacement(self, tmp_path):
        from media_preview_generator.processing.multi_server import _replacement_video

        root = self._tv_root(tmp_path)
        show = root / "Daily"
        _video(show / "Daily 2024-05-01-sample.mkv")
        missing = show / "Season 1" / "Daily 2024-05-01.mkv"
        missing.parent.mkdir(parents=True)

        assert _replacement_video(str(missing), movie_library=False, library_roots=[str(root)]) is None

    def test_another_show_s_dated_episode_in_the_series_folder_is_not_a_replacement(self, tmp_path):
        from media_preview_generator.processing.multi_server import _replacement_video

        root = self._tv_root(tmp_path)
        show = root / "Anime"
        _video(show / "Other Daily 2024-05-01.mkv")
        missing = show / "Season 1" / "Daily 2024-05-01.mkv"
        missing.parent.mkdir(parents=True)

        assert _replacement_video(str(missing), movie_library=False, library_roots=[str(root)]) is None

    def test_the_same_show_s_dated_episode_in_the_series_folder_is_a_replacement(self, tmp_path):
        from media_preview_generator.processing.multi_server import _replacement_video

        root = self._tv_root(tmp_path)
        show = root / "Daily"
        _video(show / "Daily - 2024-05-01.mkv")
        missing = show / "Season 1" / "Daily 2024.05.01.mkv"
        missing.parent.mkdir(parents=True)

        found = _replacement_video(str(missing), movie_library=False, library_roots=[str(root)])

        assert found == "Daily - 2024-05-01.mkv"

    def test_a_season_folder_that_is_a_symlink_is_not_searched(self, tmp_path):
        from media_preview_generator.processing.multi_server import _episode_search_folders

        root = self._tv_root(tmp_path)
        show = root / "Show (2020)"
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        show.mkdir(parents=True)
        (show / "Season 01").symlink_to(elsewhere, target_is_directory=True)
        (show / "Season 02").mkdir()

        assert _episode_search_folders(str(show), [str(root)]) == [str(show), str(show / "Season 02")]

    def test_another_show_s_episode_in_the_series_folder_is_not_a_replacement(self, tmp_path):
        from media_preview_generator.processing.multi_server import _replacement_video

        root = self._tv_root(tmp_path)
        anime = root / "Anime"
        _video(anime / "B S01E01.mkv")
        missing = anime / "Season 1" / "A S01E01.mkv"
        missing.parent.mkdir(parents=True)

        assert _replacement_video(str(missing), movie_library=False, library_roots=[str(root)]) is None

    def test_the_same_show_under_another_spelling_of_its_title_is_a_replacement(self, tmp_path):
        from media_preview_generator.processing.multi_server import _replacement_video

        root = self._tv_root(tmp_path)
        show = root / "Show Name"
        _video(show / "Show.Name.S01E05.1080p.mkv")
        missing = show / "Season 1" / "Show Name - S01E05 - Old.mkv"
        missing.parent.mkdir(parents=True)

        assert _replacement_video(str(missing), movie_library=False, library_roots=[str(root)]) == (
            "Show.Name.S01E05.1080p.mkv"
        )

    def test_a_different_episode_is_not_a_replacement(self, tmp_path):
        from media_preview_generator.processing.multi_server import _replacement_video

        root = self._tv_root(tmp_path)
        show = root / "Show (2020)"
        _video(show / "Season 01" / "Show (2020) - S01E06 - Next.mkv")
        _video(show / "Show (2020) - S02E05 - Wrong Season.mkv")

        assert (
            _replacement_video(
                str(show / "Show (2020) - S01E05 - Old.mkv"), movie_library=False, library_roots=[str(root)]
            )
            is None
        )

    def test_a_file_directly_in_a_library_folder_never_reads_as_replaced(self, mock_config_for_processing, tmp_path):
        # A stale mount can show the library folder with only a leftover: nothing seen there proves a deletion.
        root = self._tv_root(tmp_path)
        _video(root / "Season 01" / "Show - S01E05 - New.mkv")
        missing = root / "Show - S01E05 - Old.mkv"

        self._assert_retries(self._run(missing, _emby_registry(root), mock_config_for_processing), missing)

    def test_an_unmounted_library_folder_never_reads_as_replaced(self, mock_config_for_processing, tmp_path):
        root = tmp_path / "not-mounted"
        missing = root / "Show (2020)" / "Show (2020) - S01E05 - Old.mkv"

        self._assert_retries(self._run(missing, _emby_registry(root), mock_config_for_processing), missing)

    def test_at_most_fifty_season_subfolders_are_searched(self, tmp_path):
        from media_preview_generator.processing.multi_server import _MAX_SEASON_SUBFOLDERS, _episode_search_folders

        root = self._tv_root(tmp_path)
        show = root / "Show (2020)"
        for number in range(1, _MAX_SEASON_SUBFOLDERS + 11):
            (show / f"Season {number:03d}").mkdir(parents=True)

        folders = _episode_search_folders(str(show), [str(root)])

        assert _MAX_SEASON_SUBFOLDERS == 50
        assert folders[0] == str(show)
        assert len(folders) == 1 + 50


class TestSourceReplacedOnAnotherDisk:
    """A library spread over several disks: the file that replaced a missing one can land on another of them.

    Production, 2026-09-29/30: Sonarr imported upgrades onto a different disk of the TV library than the file they
    replaced. Every such file was reported "not found", retried, and the job blamed on path mappings (22 of 22), while
    every replacement that landed on the same disk ended as "replaced by a newer file" (6 of 6).

    The same rule as in the file's own folder applies to the same folder under each other folder of its library, and
    only what is seen there counts: a disk that's missing or empty says nothing, and the missing file's own disk must
    still look plainly mounted.
    """

    SHOW = "Brothers (2026)"
    OLD = "Brothers (2026) - S01E03 - Little Woody [WEBDL-1080p]-RAWR.mkv"
    NEW = "Brothers (2026) - S01E03 - Little Woody [WEBDL-1080p]-HONE.mkv"

    _run = staticmethod(TestSourceGoneFromDisk._run)
    _assert_retries = staticmethod(TestSourceGoneFromDisk._assert_retries)

    @staticmethod
    def _mounted(disk: Path) -> Path:
        """A disk that looks plainly mounted: its library folder holds some other show."""
        _video(disk / "TV Shows" / "Other Show (2019)" / "Season 01" / "Other Show (2019) - S01E01 - Pilot.mkv")
        return disk

    @classmethod
    def _disks(cls, tmp_path: Path, count: int = 2) -> list[Path]:
        return [cls._mounted(tmp_path / f"disk{n}") for n in range(1, count + 1)]

    def _assert_replaced(self, result, missing: Path, replacement: str = NEW) -> None:
        assert result.status is MultiServerStatus.SKIPPED_SOURCE_GONE
        assert result.message == f"Skipped: replaced by a newer file ({replacement})"
        assert result.canonical_path == str(missing)
        assert result.publishers == []

    @pytest.mark.parametrize("mapped", [True, False], ids=["one-mapping-per-disk", "no-mappings"])
    def test_replacement_on_another_disk_with_the_show_gone_from_this_one(
        self, mock_config_for_processing, tmp_path, mapped
    ):
        disk1, disk2 = self._disks(tmp_path)
        missing = disk1 / "TV Shows" / self.SHOW / "Season 01" / self.OLD
        _video(disk2 / "TV Shows" / self.SHOW / "Season 01" / self.NEW)

        result = self._run(missing, _spanning_registry([disk1, disk2], mapped=mapped), mock_config_for_processing)

        self._assert_replaced(result, missing)

    def test_replacement_on_another_disk_with_other_episodes_still_on_this_one(
        self, mock_config_for_processing, tmp_path
    ):
        disk1, disk2 = self._disks(tmp_path)
        season = disk1 / "TV Shows" / self.SHOW / "Season 01"
        _video(season / "Brothers (2026) - S01E01 - On the Road.mkv")
        missing = season / self.OLD
        _video(disk2 / "TV Shows" / self.SHOW / "Season 01" / self.NEW)

        result = self._run(missing, _spanning_registry([disk1, disk2]), mock_config_for_processing)

        self._assert_replaced(result, missing)

    def test_replacement_on_the_third_disk_past_one_without_the_show(self, mock_config_for_processing, tmp_path):
        disk1, disk2, disk3 = self._disks(tmp_path, 3)
        missing = disk1 / "TV Shows" / self.SHOW / "Season 01" / self.OLD
        _video(disk3 / "TV Shows" / self.SHOW / "Season 01" / self.NEW)

        result = self._run(missing, _spanning_registry([disk1, disk2, disk3]), mock_config_for_processing)

        self._assert_replaced(result, missing)

    def test_replacement_in_the_files_own_folder_is_named_before_one_on_another_disk(
        self, mock_config_for_processing, tmp_path
    ):
        disk1, disk2 = self._disks(tmp_path)
        season = disk1 / "TV Shows" / self.SHOW / "Season 01"
        _video(season / "Brothers (2026) - S01E03 - Little Woody-SAME-DISK.mkv")
        missing = season / self.OLD
        _video(disk2 / "TV Shows" / self.SHOW / "Season 01" / self.NEW)

        result = self._run(missing, _spanning_registry([disk1, disk2]), mock_config_for_processing)

        self._assert_replaced(result, missing, "Brothers (2026) - S01E03 - Little Woody-SAME-DISK.mkv")

    @pytest.mark.parametrize("kind", ["movies", "movie"], ids=["emby-movies", "plex-movie"])
    def test_movie_replaced_by_the_one_feature_in_its_folder_on_another_disk(
        self, mock_config_for_processing, tmp_path, kind
    ):
        disks = [tmp_path / "disk1", tmp_path / "disk2"]
        for disk in disks:
            _video(disk / "Movies" / "Kept Movie (2001)" / "Kept Movie (2001).mkv")
        missing = disks[0] / "Movies" / "Film (2021)" / "Film (2021) - 1080p-GRP.mkv"
        _video(disks[1] / "Movies" / "Film (2021)" / "Film (2021) - 2160p.mkv")
        _video(disks[1] / "Movies" / "Film (2021)" / "Film (2021)-trailer.mkv")

        result = self._run(missing, _spanning_registry(disks, folder="Movies", kind=kind), mock_config_for_processing)

        self._assert_replaced(result, missing, "Film (2021) - 2160p.mkv")

    def test_no_replacement_on_any_disk_still_retries(self, mock_config_for_processing, tmp_path):
        disk1, disk2 = self._disks(tmp_path)
        missing = disk1 / "TV Shows" / self.SHOW / "Season 01" / self.OLD
        _video(disk2 / "TV Shows" / self.SHOW / "Season 01" / "Brothers (2026) - S01E01 - On the Road.mkv")
        _video(disk2 / "TV Shows" / self.SHOW / "Season 02" / "Brothers (2026) - S02E03 - Other Season.mkv")

        self._assert_retries(
            self._run(missing, _spanning_registry([disk1, disk2]), mock_config_for_processing), missing
        )

    @pytest.mark.parametrize("state", ["missing", "empty", "empty-library-folder"])
    def test_other_disk_missing_or_empty_still_retries(self, mock_config_for_processing, tmp_path, state):
        """A disk that isn't mounted (or shows a stale, empty underlay) holds nothing to see: not proof of anything."""
        disk1, disk2 = self._mounted(tmp_path / "disk1"), tmp_path / "disk2"
        if state == "empty":
            disk2.mkdir()
        elif state == "empty-library-folder":
            (disk2 / "TV Shows").mkdir(parents=True)
        missing = disk1 / "TV Shows" / self.SHOW / "Season 01" / self.OLD

        self._assert_retries(
            self._run(missing, _spanning_registry([disk1, disk2]), mock_config_for_processing), missing
        )

    @pytest.mark.parametrize("state", ["missing", "empty"])
    def test_one_unmounted_disk_does_not_hide_a_replacement_on_another(
        self, mock_config_for_processing, tmp_path, state
    ):
        disk1, disk2, disk3 = self._mounted(tmp_path / "disk1"), tmp_path / "disk2", self._mounted(tmp_path / "disk3")
        if state == "empty":
            disk2.mkdir()
        missing = disk1 / "TV Shows" / self.SHOW / "Season 01" / self.OLD
        _video(disk3 / "TV Shows" / self.SHOW / "Season 01" / self.NEW)

        result = self._run(missing, _spanning_registry([disk1, disk2, disk3]), mock_config_for_processing)

        self._assert_replaced(result, missing)

    @pytest.mark.parametrize("state", ["missing", "empty", "empty-library-folder"])
    def test_files_own_disk_unmounted_still_retries_whatever_another_disk_holds(
        self, mock_config_for_processing, tmp_path, state
    ):
        """The missing file may be sitting on its own disk, out of sight: a same-episode file elsewhere proves nothing."""
        disk1, disk2 = tmp_path / "disk1", self._mounted(tmp_path / "disk2")
        if state == "empty":
            disk1.mkdir()
        elif state == "empty-library-folder":
            (disk1 / "TV Shows").mkdir(parents=True)
        missing = disk1 / "TV Shows" / self.SHOW / "Season 01" / self.OLD
        _video(disk2 / "TV Shows" / self.SHOW / "Season 01" / self.NEW)

        self._assert_retries(
            self._run(missing, _spanning_registry([disk1, disk2]), mock_config_for_processing), missing
        )

    def test_same_episode_in_another_library_on_another_disk_still_retries(self, mock_config_for_processing, tmp_path):
        """Another library's copy (a 4K library on its own disk) is a different file, not this one's replacement."""
        disk1, disk2 = self._disks(tmp_path)
        cfg = _server_config(
            server_id="emby-1",
            server_type=ServerType.EMBY,
            libraries=[
                Library(id="1", name="TV", remote_paths=(str(disk1 / "TV Shows"),), enabled=True),
                Library(id="2", name="TV 4K", remote_paths=(str(disk2 / "TV Shows"),), enabled=True),
            ],
        )
        cfg["path_mappings"] = [{"remote_prefix": str(d), "local_prefix": str(d)} for d in (disk1, disk2)]
        season = disk1 / "TV Shows" / self.SHOW / "Season 01"
        _video(season / "Brothers (2026) - S01E01 - On the Road.mkv")
        missing = season / self.OLD
        _video(disk2 / "TV Shows" / self.SHOW / "Season 01" / "Brothers (2026) - S01E03 - Little Woody [2160p].mkv")

        self._assert_retries(
            self._run(missing, ServerRegistry.from_settings([cfg]), mock_config_for_processing), missing
        )

    def test_same_named_file_on_another_disk_is_not_a_replacement(self, tmp_path):
        """The file itself on another disk of its library has moved, not been replaced (Intro & Credits asks this
        without previews' sibling-mount rebind in front of it)."""
        from media_preview_generator.processing.multi_server import source_replaced_reason

        disk1, disk2 = self._disks(tmp_path)
        missing = disk1 / "TV Shows" / self.SHOW / "Season 01" / self.OLD
        _video(disk2 / "TV Shows" / self.SHOW / "Season 01" / self.OLD)

        assert source_replaced_reason(str(missing), _spanning_registry([disk1, disk2])) is None


class TestSinglePublisher:
    def test_emby_publisher_runs_one_ffmpeg_pass(self, mock_config_for_processing, tmp_path):
        media_dir = tmp_path / "data" / "movies" / "Test (2024)"
        media_file = _seed_canonical_file(media_dir)

        registry = ServerRegistry.from_settings(
            [
                _server_config(
                    server_id="emby-1",
                    server_type=ServerType.EMBY,
                    libraries=[
                        Library(
                            id="1",
                            name="Movies",
                            remote_paths=(str(tmp_path / "data" / "movies"),),
                            enabled=True,
                        )
                    ],
                    output={"adapter": "emby_sidecar", "width": 320, "frame_interval": 10},
                )
            ],
        )

        # Mock FFmpeg frame generation: drop synthetic frames into the tmp dir.
        def fake_generate_images(video_file, output_folder, *args, **kwargs):
            _populate_frames(output_folder, count=5)
            return (True, 5, "h264", 1.0, 30.0, None)

        with patch(
            "media_preview_generator.processing.multi_server.generate_images",
            side_effect=fake_generate_images,
        ) as gen:
            result = process_canonical_path(
                canonical_path=str(media_file),
                registry=registry,
                config=mock_config_for_processing,
            )

        assert result.status is MultiServerStatus.PUBLISHED
        assert result.frame_count == 5
        assert len(result.publishers) == 1
        assert result.publishers[0].status in _PUBLISHED_LIKE_STATUSES
        # Exactly one FFmpeg pass — the cornerstone of the multi-server design.
        assert gen.call_count == 1

        # Sidecar BIF appeared next to the media.
        sidecar = media_dir / "Test (2024)-320-10.bif"
        assert sidecar.exists()

    def test_worker_thread_cap_reaches_generate_images(self, mock_config_for_processing, tmp_path):
        """A GPU worker's own ``ffmpeg_threads`` must reach the FFmpeg call, not just this function."""
        media_dir = tmp_path / "data" / "movies" / "Test (2024)"
        media_file = _seed_canonical_file(media_dir)
        registry = ServerRegistry.from_settings(
            [
                _server_config(
                    server_id="emby-1",
                    server_type=ServerType.EMBY,
                    libraries=[
                        Library(id="1", name="Movies", remote_paths=(str(tmp_path / "data" / "movies"),), enabled=True)
                    ],
                    output={"adapter": "emby_sidecar", "width": 320, "frame_interval": 10},
                )
            ],
        )

        def fake_generate_images(video_file, output_folder, *args, **kwargs):
            _populate_frames(output_folder, count=5)
            return (True, 5, "h264", 1.0, 30.0, None)

        with patch(
            "media_preview_generator.processing.multi_server.generate_images",
            side_effect=fake_generate_images,
        ) as gen:
            process_canonical_path(
                canonical_path=str(media_file),
                registry=registry,
                config=mock_config_for_processing,
                gpu="NVIDIA",
                gpu_device_path="cuda:0",
                ffmpeg_threads_override=3,
            )

        assert gen.call_args.kwargs["ffmpeg_threads_override"] == 3


class TestMultiPublisherFanOut:
    def test_one_pass_feeds_emby_and_jellyfin(self, mock_config_for_processing, tmp_path):
        media_dir = tmp_path / "data" / "movies" / "Test (2024)"
        media_file = _seed_canonical_file(media_dir)
        media_root = str(tmp_path / "data" / "movies")

        registry = ServerRegistry.from_settings(
            [
                _server_config(
                    server_id="emby-1",
                    server_type=ServerType.EMBY,
                    libraries=[Library(id="1", name="Movies", remote_paths=(media_root,), enabled=True)],
                    output={"adapter": "emby_sidecar", "width": 320, "frame_interval": 10},
                ),
                _server_config(
                    server_id="jelly-1",
                    server_type=ServerType.JELLYFIN,
                    libraries=[Library(id="9", name="Movies", remote_paths=(media_root,), enabled=True)],
                    output={"adapter": "jellyfin_trickplay", "width": 320, "frame_interval": 10},
                ),
            ],
        )

        def fake_generate_images(video_file, output_folder, *args, **kwargs):
            _populate_frames(output_folder, count=12)
            return (True, 12, "h264", 1.0, 30.0, None)

        with patch(
            "media_preview_generator.processing.multi_server.generate_images",
            side_effect=fake_generate_images,
        ) as gen:
            result = process_canonical_path(
                canonical_path=str(media_file),
                registry=registry,
                config=mock_config_for_processing,
                item_id_by_server={"jelly-1": "jf-item-id"},
            )

        # One pass, two publishers, both succeed.
        assert gen.call_count == 1
        assert result.status is MultiServerStatus.PUBLISHED
        assert len(result.publishers) == 2
        statuses = {p.server_id: p.status for p in result.publishers}
        assert statuses["emby-1"] in _PUBLISHED_LIKE_STATUSES
        assert statuses["jelly-1"] in _PUBLISHED_LIKE_STATUSES

        # Both formats landed on disk in the layouts each vendor expects.
        assert (media_dir / "Test (2024)-320-10.bif").exists()
        assert (media_dir / "Test (2024).trickplay" / "320 - 10x10" / "0.jpg").exists()


class TestOwnersAfterASiblingMountRebind:
    """A file found on another mount has its owners worked out again, for publishing and for reuse (F0496)."""

    @staticmethod
    def _registry(tmp_path, *, pin_only_stale: bool = False):
        mappings = [
            {"plex_prefix": str(tmp_path / disk), "local_prefix": str(tmp_path / disk)} for disk in ("stale", "live")
        ]

        def server(server_id, server_type, disks):
            cfg = _server_config(
                server_id=server_id,
                server_type=server_type,
                libraries=[
                    Library(id=str(n), name="Movies", remote_paths=(str(tmp_path / disk),), enabled=True)
                    for n, disk in enumerate(disks)
                ],
            )
            cfg["path_mappings"] = mappings
            return cfg

        jellyfin_disks = ("stale",) if pin_only_stale else ("stale", "live")
        return ServerRegistry.from_settings(
            [
                server("emby-1", ServerType.EMBY, ("live",)),
                server("jelly-1", ServerType.JELLYFIN, jellyfin_disks),
            ]
        )

    def test_reuses_the_preview_of_a_server_that_owns_only_the_new_mount(self, mock_config_for_processing, tmp_path):
        from media_preview_generator.output.journal import write_meta

        media_file = _seed_canonical_file(tmp_path / "live", name="Movie.mkv")
        emby_bif = media_file.parent / "Movie-320-10.bif"
        frame = io.BytesIO()
        Image.new("RGB", (320, 180), (10, 20, 30)).save(frame, "JPEG")
        TestCrossServerBifReuse._write_real_bif(emby_bif, [frame.getvalue()] * 3, interval_ms=10_000)
        write_meta([emby_bif], str(media_file), publisher="emby_sidecar")
        mock_config_for_processing.plex_bif_frame_interval = 10

        with patch("media_preview_generator.processing.multi_server.generate_images") as generate:
            result = process_canonical_path(
                canonical_path=str(tmp_path / "stale" / "Movie.mkv"),
                registry=self._registry(tmp_path),
                config=mock_config_for_processing,
                item_id_by_server={"jelly-1": "jf-item"},
            )

        assert generate.call_count == 0
        assert {p.server_id: p.frame_source for p in result.publishers} == {
            "emby-1": "output_existed",
            "jelly-1": "cache_hit",
        }

    def test_job_limited_to_a_server_without_the_new_mount_has_no_owner(self, mock_config_for_processing, tmp_path):
        _seed_canonical_file(tmp_path / "live", name="Movie.mkv")

        with patch("media_preview_generator.processing.multi_server.generate_images") as generate:
            result = process_canonical_path(
                canonical_path=str(tmp_path / "stale" / "Movie.mkv"),
                registry=self._registry(tmp_path, pin_only_stale=True),
                config=mock_config_for_processing,
                server_id_filter="jelly-1",
            )

        assert generate.call_count == 0
        assert result.status is MultiServerStatus.NO_OWNERS
        assert result.message == "No Previews library of this job's servers (jelly-1) holds the file where it is now"

    def test_job_limited_to_one_of_two_owners_publishes_to_it_alone(self, mock_config_for_processing, tmp_path):
        """Jellyfin holds both mounts and is the job's pin; Emby holds only the new one, lends its preview and is left
        alone."""
        from media_preview_generator.output.journal import write_meta

        media_file = _seed_canonical_file(tmp_path / "live", name="Movie.mkv")
        emby_bif = media_file.parent / "Movie-320-10.bif"
        frame = io.BytesIO()
        Image.new("RGB", (320, 180), (10, 20, 30)).save(frame, "JPEG")
        TestCrossServerBifReuse._write_real_bif(emby_bif, [frame.getvalue()] * 3, interval_ms=10_000)
        write_meta([emby_bif], str(media_file), publisher="emby_sidecar")
        mock_config_for_processing.plex_bif_frame_interval = 10

        with patch("media_preview_generator.processing.multi_server.generate_images") as generate:
            result = process_canonical_path(
                canonical_path=str(tmp_path / "stale" / "Movie.mkv"),
                registry=self._registry(tmp_path),
                config=mock_config_for_processing,
                item_id_by_server={"jelly-1": "jf-item"},
                server_id_filter="jelly-1",
            )

        assert generate.call_count == 0
        assert {p.server_id: p.frame_source for p in result.publishers} == {"jelly-1": "cache_hit"}

    def test_a_new_mount_that_is_in_no_library_has_no_owner(self, mock_config_for_processing, tmp_path):
        _seed_canonical_file(tmp_path / "live", name="Movie.mkv")
        cfg = _server_config(
            server_id="emby-1",
            server_type=ServerType.EMBY,
            libraries=[Library(id="1", name="Movies", remote_paths=(str(tmp_path / "stale"),), enabled=True)],
        )
        cfg["path_mappings"] = [
            {"plex_prefix": str(tmp_path / disk), "local_prefix": str(tmp_path / disk)} for disk in ("stale", "live")
        ]

        with patch("media_preview_generator.processing.multi_server.generate_images") as generate:
            result = process_canonical_path(
                canonical_path=str(tmp_path / "stale" / "Movie.mkv"),
                registry=ServerRegistry.from_settings([cfg]),
                config=mock_config_for_processing,
            )

        assert generate.call_count == 0
        assert result.status is MultiServerStatus.NO_OWNERS
        assert result.message == "No server has an enabled library holding the file where it is now"


class TestCancelledWhileAnotherJobHasTheFile:
    def test_cancel_while_waiting_for_the_lock_leaves_the_other_job_holding_it(
        self, mock_config_for_processing, tmp_path
    ):
        media_file = _seed_canonical_file(tmp_path / "movies", name="Movie.mkv")
        registry = ServerRegistry.from_settings(
            [
                _server_config(
                    server_id="emby-1",
                    server_type=ServerType.EMBY,
                    libraries=[Library(id="1", name="Movies", remote_paths=(str(media_file.parent),), enabled=True)],
                )
            ]
        )
        mock_config_for_processing.tmp_folder = str(tmp_path / "tmp")
        lock = get_frame_cache(base_dir=os.path.join(mock_config_for_processing.tmp_folder, "frame_cache"))
        other_job = lock.generation_lock(str(media_file))
        other_job.acquire()
        try:
            with patch("media_preview_generator.processing.multi_server.generate_images") as generate:
                with pytest.raises(CancellationError):
                    process_canonical_path(
                        canonical_path=str(media_file),
                        registry=registry,
                        config=mock_config_for_processing,
                        cancel_check=lambda: True,
                    )
            assert generate.call_count == 0
            assert other_job.locked()
        finally:
            other_job.release()


class TestCrossServerBifReuse:
    """When one publisher already has a fresh BIF for an unchanged
    source file, unpack it and feed the frames to a sibling publisher
    instead of running FFmpeg again. The user's ask: "if all servers
    selected and one has BIF files we reuse that for the others
    regardless of when it was created, as long as the files are the same."
    """

    @staticmethod
    def _write_real_bif(path: Path, frames: list[bytes], *, interval_ms: int, timestamp_step: int = 1) -> None:
        """Write a minimally valid BIF that round-trips through unpack_bif_to_jpegs.

        ``timestamp_step`` 1 numbers the index 0, 1, 2… as this app does; another writer leaves ``interval_ms`` at 0
        and counts seconds (``timestamp_step`` 5 for a frame every 5 s).
        """
        import array
        import struct

        magic = [0x89, 0x42, 0x49, 0x46, 0x0D, 0x0A, 0x1A, 0x0A]
        count = len(frames)
        with open(path, "wb") as f:
            array.array("B", magic).tofile(f)
            f.write(struct.pack("<I", 0))  # version
            f.write(struct.pack("<I", count))
            f.write(struct.pack("<I", interval_ms))
            array.array("B", [0x00] * 44).tofile(f)
            table_size = 8 + (8 * count)
            image_offset = 64 + table_size
            for i, frame in enumerate(frames):
                f.write(struct.pack("<I", i * timestamp_step))
                f.write(struct.pack("<I", image_offset))
                image_offset += len(frame)
            f.write(struct.pack("<I", 0xFFFFFFFF))
            f.write(struct.pack("<I", image_offset))
            for frame in frames:
                f.write(frame)

    def test_emby_existing_bif_feeds_jellyfin_without_running_ffmpeg(self, mock_config_for_processing, tmp_path):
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
        self._write_real_bif(existing_bif, real_frames, interval_ms=10_000)
        mock_config_for_processing.plex_bif_frame_interval = 10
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
                    output={"adapter": "emby_sidecar", "width": 320, "frame_interval": 10},
                ),
                _server_config(
                    server_id="jelly-1",
                    server_type=ServerType.JELLYFIN,
                    libraries=[Library(id="9", name="Movies", remote_paths=(media_root,), enabled=True)],
                    output={"adapter": "jellyfin_trickplay", "width": 320, "frame_interval": 10},
                ),
            ],
        )

        with patch(
            "media_preview_generator.processing.multi_server.generate_images",
        ) as gen:
            result = process_canonical_path(
                canonical_path=str(media_file),
                registry=registry,
                config=mock_config_for_processing,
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
        assert statuses["jelly-1"] in _PUBLISHED_LIKE_STATUSES
        # Emby's existing output exists on disk so the publisher takes
        # the skip path. Pre-fix this returned PUBLISHED_PENDING_REGISTRATION
        # — but Emby's resolver hard-codes ``None`` so PENDING was
        # unsatisfiable and the chain exhausted at attempt 5 (live
        # regression ``retry-3d1cfc6394a78c5a`` 2026-05-10). Path-based
        # ``/Library/Media/Updated`` IS Emby's registration mechanism
        # and runs on every dispatch, so SKIPPED_OUTPUT_EXISTS is the
        # correct terminal state — there's nothing useful left for a
        # retry to do.
        assert statuses["emby-1"] is PublisherStatus.SKIPPED_OUTPUT_EXISTS

    def test_single_publisher_does_not_attempt_bif_reuse(self, mock_config_for_processing, tmp_path):
        """With only one owning publisher there's nobody to share BIF
        with. The all_fresh short-circuit handles "BIF exists, fresh"
        already; the cross-server reuse path must stay out of the way."""
        media_dir = tmp_path / "data" / "movies"
        media_file = _seed_canonical_file(media_dir, name="Solo (2024).mkv")
        media_root = str(media_dir)

        # NO existing BIF — generate_images MUST run (no reuse possible).
        registry = ServerRegistry.from_settings(
            [
                _server_config(
                    server_id="emby-1",
                    server_type=ServerType.EMBY,
                    libraries=[Library(id="1", name="Movies", remote_paths=(media_root,), enabled=True)],
                    output={"adapter": "emby_sidecar", "width": 320, "frame_interval": 10},
                ),
            ],
        )

        def fake_generate_images(video_file, output_folder, *args, **kwargs):
            _populate_frames(output_folder, count=4)
            return (True, 4, "h264", 1.0, 30.0, None)

        with patch(
            "media_preview_generator.processing.multi_server.generate_images",
            side_effect=fake_generate_images,
        ) as gen:
            result = process_canonical_path(
                canonical_path=str(media_file),
                registry=registry,
                config=mock_config_for_processing,
            )

        assert gen.call_count == 1
        assert result.publishers[0].status in _PUBLISHED_LIKE_STATUSES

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

        mock_config.plex_bif_frame_interval = 5
        mock_config.tmp_folder = str(tmp_path / "tmp")
        media_root = tmp_path / "data" / "movies"
        media_file = _seed_canonical_file(media_root / "Test (2024)")
        buf = BytesIO()
        Image.new("RGB", (320, 180), (10, 20, 30)).save(buf, "JPEG", quality=70)
        plex_bif = tmp_path / "plexcfg" / "index-sd.bif"
        plex_bif.parent.mkdir(parents=True)
        frames_in_plex_bif = self._DURATION_S * 1000 // plex_bif_interval_ms
        self._write_real_bif(
            plex_bif,
            [buf.getvalue()] * frames_in_plex_bif,
            interval_ms=plex_bif_interval_ms if header_interval_ms is None else header_interval_ms,
            timestamp_step=timestamp_step,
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
                        "frame_interval": 5,
                    },
                ),
                _server_config(
                    server_id="emby-1",
                    server_type=ServerType.EMBY,
                    libraries=[library],
                    output={"adapter": "emby_sidecar", "width": 320, "frame_interval": 5},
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
            calls.append({"video_file": video_file, "interval": config.plex_bif_frame_interval})
            count = self._DURATION_S // config.plex_bif_frame_interval
            _populate_frames(output_folder, count=count)
            return (True, count, "h264", 1.0, 30.0, None)

        with (
            patch(
                "media_preview_generator.output.plex_bundle.PlexBundleAdapter.compute_output_paths",
                return_value=[plex_bif],
            ),
            patch(
                "media_preview_generator.processing.multi_server.generate_images",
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

    def test_sibling_bif_is_reused_when_interval_matches(self, mock_config_for_processing, tmp_path):
        result, emby_bif, calls = self._dispatch_plex_bif_to_emby_at_5s(
            mock_config_for_processing, tmp_path, plex_bif_interval_ms=5000
        )

        assert calls == []
        sources = {p.server_id: p.frame_source for p in result.publishers}
        assert sources["emby-1"] == "cache_hit"
        meta = read_bif_metadata(str(emby_bif))
        assert (meta.frame_count, meta.frame_interval_ms) == (20, 5000)
        # The unpacked frames enter the cache stamped with the settings they were checked against.
        canonical_path = str(tmp_path / "data" / "movies" / "Test (2024)" / "Test (2024).mkv")
        assert get_frame_cache().get(canonical_path, extraction_key=(5, 4, "hable")) is not None

    def test_job_limited_to_emby_reuses_plex_bif(self, mock_config_for_processing, tmp_path):
        """A job Emby started publishes to Emby only, but still borrows Plex's preview of the same file (#441)."""
        result, emby_bif, calls = self._dispatch_plex_bif_to_emby_at_5s(
            mock_config_for_processing, tmp_path, plex_bif_interval_ms=5000, pin="emby-1"
        )

        assert calls == [], "FFmpeg ran although Plex already had a preview of this file at the current interval"
        assert [(p.server_id, p.frame_source) for p in result.publishers] == [("emby-1", "cache_hit")]
        meta = read_bif_metadata(str(emby_bif))
        assert (meta.frame_count, meta.frame_interval_ms) == (20, 5000)

    def test_job_limited_to_emby_extracts_when_plex_bif_interval_differs(self, mock_config_for_processing, tmp_path):
        """Borrowing for a single-server job keeps the interval check: a 10 s Plex BIF never feeds a 5 s Emby one."""
        result, emby_bif, calls = self._dispatch_plex_bif_to_emby_at_5s(
            mock_config_for_processing, tmp_path, plex_bif_interval_ms=10_000, pin="emby-1"
        )

        assert len(calls) == 1
        assert [(p.server_id, p.frame_source) for p in result.publishers] == [("emby-1", "extracted")]

    def test_frames_left_in_the_slot_are_not_published_with_the_sibling_bif(self, mock_config_for_processing, tmp_path):
        """A cancelled extraction, or the previous run of the app, leaves frames in the slot with no cache entry. The
        sibling BIF unpacked there must give Emby Plex's 20 frames, not those with the leftovers after them."""
        result, emby_bif, calls = self._dispatch_plex_bif_to_emby_at_5s(
            mock_config_for_processing, tmp_path, plex_bif_interval_ms=5000, slot_leftovers=7
        )

        assert calls == []
        sources = {p.server_id: p.frame_source for p in result.publishers}
        assert sources["emby-1"] == "cache_hit"
        meta = read_bif_metadata(str(emby_bif))
        assert (meta.frame_count, meta.frame_interval_ms) == (20, 5000)

    def test_sibling_bif_is_skipped_when_interval_differs(self, mock_config_for_processing, tmp_path):
        """A Plex BIF written at 10 s before the user switched to 5 s must not feed Emby's 5 s BIF."""
        result, emby_bif, calls = self._dispatch_plex_bif_to_emby_at_5s(
            mock_config_for_processing, tmp_path, plex_bif_interval_ms=10_000
        )

        canonical_path = str(tmp_path / "data" / "movies" / "Test (2024)" / "Test (2024).mkv")
        assert calls == [{"video_file": canonical_path, "interval": 5}]
        sources = {p.server_id: p.frame_source for p in result.publishers}
        assert sources["emby-1"] == "extracted"
        meta = read_bif_metadata(str(emby_bif))
        assert (meta.frame_count, meta.frame_interval_ms) == (20, 5000), (
            f"Emby's 5 s BIF holds {meta.frame_count} frames; 10 means the 10 s Plex BIF was unpacked into it"
        )

    def test_sibling_bif_another_writer_made_is_never_reused(self, mock_config_for_processing, tmp_path):
        """A BIF with 0 in its header and seconds in its index (another writer, width and quality unknown) is read as
        a frame every 5 s by the Inspector, but frame reuse goes by the header field this app writes, so it's skipped."""
        result, emby_bif, calls = self._dispatch_plex_bif_to_emby_at_5s(
            mock_config_for_processing, tmp_path, plex_bif_interval_ms=5000, header_interval_ms=0, timestamp_step=5
        )

        plex_bif = tmp_path / "plexcfg" / "index-sd.bif"
        assert read_bif_metadata(str(plex_bif)).frame_interval_ms == 5000
        canonical_path = str(tmp_path / "data" / "movies" / "Test (2024)" / "Test (2024).mkv")
        assert calls == [{"video_file": canonical_path, "interval": 5}]
        sources = {p.server_id: p.frame_source for p in result.publishers}
        assert sources["emby-1"] == "extracted"

    def test_sibling_bif_is_skipped_when_header_unreadable(self, mock_config_for_processing, tmp_path):
        """A Plex BIF cut off inside its header can't prove its interval, so Emby gets freshly extracted frames."""
        warnings: list[str] = []
        handler_id = logger.add(warnings.append, level="WARNING", format="{message}")
        try:
            result, emby_bif, calls = self._dispatch_plex_bif_to_emby_at_5s(
                mock_config_for_processing, tmp_path, plex_bif_interval_ms=5000, truncate_plex_bif_to=12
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

    def test_skip_line_names_the_frame_spacing_when_another_program_made_the_bif(
        self, mock_config_for_processing, tmp_path
    ):
        """Issue #444: a Plex-made BIF (0 in its header) was logged as "a frame every 0 ms"."""
        lines: list[str] = []
        handler_id = logger.add(lines.append, level="INFO", format="{message}")
        try:
            self._dispatch_plex_bif_to_emby_at_5s(
                mock_config_for_processing, tmp_path, plex_bif_interval_ms=2000, header_interval_ms=0, timestamp_step=2
            )
        finally:
            logger.remove(handler_id)

        skip = [line for line in lines if line.startswith("Not reusing ")]
        assert len(skip) == 1, lines
        assert "another program made it" in skip[0] and "a frame every 2000 ms" in skip[0], skip
        assert "every 0 ms" not in skip[0]

    def test_skip_line_names_both_intervals_when_this_app_made_the_bif(self, mock_config_for_processing, tmp_path):
        lines: list[str] = []
        handler_id = logger.add(lines.append, level="INFO", format="{message}")
        try:
            self._dispatch_plex_bif_to_emby_at_5s(mock_config_for_processing, tmp_path, plex_bif_interval_ms=10000)
        finally:
            logger.remove(handler_id)

        skip = [line for line in lines if line.startswith("Not reusing ")]
        assert len(skip) == 1, lines
        assert "it has a frame every 10000 ms, but the current setting is every 5000 ms" in skip[0], skip

    @pytest.mark.parametrize("stale_emby_sidecar", [False, True])
    def test_log_says_why_a_server_needs_a_new_preview(self, mock_config_for_processing, tmp_path, stale_emby_sidecar):
        """Issue #444: a whole-library job re-made Emby previews and the log never said whether they were missing or
        out of date. Issue #458: it names the missing file, or how the video changed. Plex's preview is current in
        both cases, so only Emby is named."""
        lines: list[str] = []
        handler_id = logger.add(lines.append, level="INFO", format="{message}")
        try:
            self._dispatch_plex_bif_to_emby_at_5s(
                mock_config_for_processing, tmp_path, plex_bif_interval_ms=5000, stale_emby_sidecar=stale_emby_sidecar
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


class TestPartialFailureIsolation:
    def test_jellyfin_missing_item_id_still_publishes(self, mock_config_for_processing, tmp_path):
        # Post-adapter-flip (needs_server_metadata=False): the Jellyfin
        # adapter writes tiles purely from canonical_path, no item_id
        # required. Both publishers succeed on the same dispatch even
        # though neither vendor is reachable (trigger_refresh failures
        # are non-fatal). This pins the "Sonarr webhook gave us no id,
        # still works" path — the 100% common case in practice since
        # Sonarr/Radarr never send Jellyfin item ids.
        media_dir = tmp_path / "data" / "movies" / "Test"
        media_file = _seed_canonical_file(media_dir)
        media_root = str(tmp_path / "data" / "movies")

        registry = ServerRegistry.from_settings(
            [
                _server_config(
                    server_id="emby-1",
                    server_type=ServerType.EMBY,
                    libraries=[Library(id="1", name="Movies", remote_paths=(media_root,), enabled=True)],
                ),
                _server_config(
                    server_id="jelly-1",
                    server_type=ServerType.JELLYFIN,
                    libraries=[Library(id="9", name="Movies", remote_paths=(media_root,), enabled=True)],
                    output={"adapter": "jellyfin_trickplay", "width": 320, "frame_interval": 10},
                ),
            ],
        )

        def fake_generate_images(video_file, output_folder, *args, **kwargs):
            _populate_frames(output_folder, count=3)
            return (True, 3, "h264", 1.0, 30.0, None)

        with patch(
            "media_preview_generator.processing.multi_server.generate_images",
            side_effect=fake_generate_images,
        ):
            result = process_canonical_path(
                canonical_path=str(media_file),
                registry=registry,
                config=mock_config_for_processing,
                schedule_retry_on_not_indexed=False,
            )

        assert result.status is MultiServerStatus.PUBLISHED
        statuses = {p.server_id: p.status for p in result.publishers}
        assert statuses["emby-1"] in _PUBLISHED_LIKE_STATUSES
        assert statuses["jelly-1"] in _PUBLISHED_LIKE_STATUSES


class TestJellyfinWithoutItemLookup:
    """Default Jellyfin sidecar publishing does not require a server item ID.

    Path-based refresh follows publication without a reverse lookup. An item
    lookup remains necessary for Jellyfin's separate off-media output layout.
    """

    def test_jellyfin_publishes_without_item_id_lookup(self, mock_config_for_processing, tmp_path):
        """Post-adapter-flip contract: Jellyfin publishes successfully
        with ``item_id=None`` (the 100% common case — Sonarr/Radarr
        never send Jellyfin item ids). The dispatcher MUST NOT call
        ``resolve_remote_path_to_item_id`` in this path because without
        the Media Preview Bridge plugin that lookup costs 30s cold
        (Pass-2 enumeration) and Mode B activation doesn't need the id.

        This replaces the old "returns SKIPPED_NOT_IN_LIBRARY when
        item_id unresolvable" contract — with the adapter flip, that
        branch is dead code for Jellyfin.
        """
        from media_preview_generator.servers._embyish import EmbyApiClient
        from media_preview_generator.servers.jellyfin import JellyfinServer

        media_dir = tmp_path / "data" / "movies"
        media_file = _seed_canonical_file(media_dir)

        registry = ServerRegistry.from_settings(
            [
                _server_config(
                    server_id="jellyfin-1",
                    server_type=ServerType.JELLYFIN,
                    libraries=[
                        Library(
                            id="1",
                            name="Movies",
                            remote_paths=(str(media_dir),),
                            enabled=True,
                        )
                    ],
                    output={"adapter": "jellyfin_trickplay", "width": 320, "frame_interval": 10},
                )
            ],
        )

        refresh_calls: list[tuple[str | None, str | None]] = []

        def fake_trigger_refresh(self, *, item_id, remote_path, deleted_paths=None):
            refresh_calls.append((item_id, remote_path))

        def fake_generate_images(video_file, output_folder, *args, **kwargs):
            _populate_frames(output_folder, count=3)
            return (True, 3, "h264", 1.0, 30.0, None)

        with (
            patch.object(EmbyApiClient, "resolve_remote_path_to_item_id") as lookup_mock,
            patch.object(JellyfinServer, "trigger_refresh", autospec=True, side_effect=fake_trigger_refresh),
            patch(
                "media_preview_generator.processing.multi_server.generate_images",
                side_effect=fake_generate_images,
            ),
        ):
            result = process_canonical_path(
                canonical_path=str(media_file),
                registry=registry,
                config=mock_config_for_processing,
                schedule_retry_on_not_indexed=False,
            )

        # Jellyfin published without needing an item_id lookup.
        assert len(result.publishers) == 1
        assert result.publishers[0].status in _PUBLISHED_LIKE_STATUSES
        assert result.status is MultiServerStatus.PUBLISHED

        # Critical dispatcher-change assertion: the expensive Pass-2
        # reverse-lookup was NEVER called. Prior code paid ~30s cold
        # for every Jellyfin dispatch — now zero when no plugin.
        lookup_mock.assert_not_called()

        # Refresh nudge still fired (path-based since no item_id).
        assert refresh_calls, "trigger_refresh was never called post-publish"
        assert refresh_calls[0][0] is None  # no item_id → path-based nudge
        assert refresh_calls[0][1] == str(media_file)


class TestSkipIfExists:
    def test_skips_publisher_when_output_already_present(self, mock_config_for_processing, tmp_path):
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

        def fake_generate_images(video_file, output_folder, *args, **kwargs):
            _populate_frames(output_folder, count=3)
            return (True, 3, "h264", 1.0, 30.0, None)

        with patch(
            "media_preview_generator.processing.multi_server.generate_images",
            side_effect=fake_generate_images,
        ):
            result = process_canonical_path(
                canonical_path=str(media_file),
                registry=registry,
                config=mock_config_for_processing,
            )

        # SKIPPED_OUTPUT_EXISTS for plain skips, PUBLISHED_PENDING_REGISTRATION
        # when the server uses per-item registration and item_id wasn't
        # resolved (so the registration calls need a retry to fire). Both
        # share the "didn't re-publish" semantics — covered by checking
        # the file wasn't rewritten + frame_source is output_existed.
        assert result.publishers[0].status in (
            PublisherStatus.SKIPPED_OUTPUT_EXISTS,
            PublisherStatus.PUBLISHED_PENDING_REGISTRATION,
        )
        # Existing file untouched — content unchanged.
        assert existing_sidecar.read_bytes() == b"already here"
        # Frame provenance: the all-fresh short-circuit means FFmpeg never
        # ran for this publisher. The badge in the Job UI relies on this
        # being "output_existed" rather than the default "extracted".
        assert result.publishers[0].frame_source == "output_existed"

    def test_regenerate_overrides_skip(self, mock_config_for_processing, tmp_path):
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

        def fake_generate_images(video_file, output_folder, *args, **kwargs):
            _populate_frames(output_folder, count=3)
            return (True, 3, "h264", 1.0, 30.0, None)

        with patch(
            "media_preview_generator.processing.multi_server.generate_images",
            side_effect=fake_generate_images,
        ):
            result = process_canonical_path(
                canonical_path=str(media_file),
                registry=registry,
                config=mock_config_for_processing,
                regenerate=True,
            )

        assert result.publishers[0].status in _PUBLISHED_LIKE_STATUSES
        assert result.publishers[0].frame_source == "extracted"
        assert existing_sidecar.read_bytes() != b"placeholder"


class TestCopiesSharingOnePlexBundle:
    """Two byte-identical files that Plex gives the same part hash — so one
    bundle and one ``index-sd.bif`` between them, as Plex itself lays it out.

    Two copies sharing one bundle used to rebuild the shared BIF every night,
    each copy finding the other's fingerprint on it. The bundle path is the
    content hash, so the first copy builds it and every later scan skips both.
    """

    _HASH = "7bd4b8cfed7b096007252de23fe3b71150b1c3af"

    def _scan(self, mock_config, registry, paths: list[Path], generated: list[str]) -> list:
        def fake_generate_images(video_file, output_folder, *args, **kwargs):
            generated.append(video_file)
            _populate_frames(output_folder, count=3, real_images=False)
            return (True, 3, "h264", 1.0, 30.0, None)

        parts = [(self._HASH, str(p)) for p in paths]
        results = []
        with (
            patch.object(PlexServer, "get_bundle_metadata", return_value=parts) as tree,
            patch.object(PlexServer, "trigger_refresh"),
            patch(
                "media_preview_generator.processing.multi_server.generate_images",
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

    def test_copies_are_not_regenerated_when_both_have_published(self, mock_config_for_processing, tmp_path):
        media_dir = tmp_path / "data" / "Sports" / "Event (2026-09-12) E94"
        original = _seed_canonical_file(media_dir, name="Event - S2026E94.mkv")
        os.utime(original, (1_789_284_991, 1_789_284_991))
        copy = media_dir / "Event - S2026E94 - pt2.mkv"
        copy.write_bytes(original.read_bytes())
        os.utime(copy, (1_789_279_158, 1_789_279_158))
        plex_config = tmp_path / "plexcfg"
        registry = ServerRegistry.from_settings(
            [
                _server_config(
                    server_id="plex-1",
                    server_type=ServerType.PLEX,
                    libraries=[Library(id="12", name="Sports", remote_paths=(str(tmp_path / "data"),), enabled=True)],
                    output={"adapter": "plex_bundle", "plex_config_folder": str(plex_config), "frame_interval": 10},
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
        results = self._scan(mock_config_for_processing, registry, [copy, original], first_night)
        assert [r.publishers[0].output_paths for r in results] == [[shared_bif], [shared_bif]]
        assert first_night == [str(copy)], "the second copy found the bundle the first one built"
        assert [r.publishers[0].status for r in results] == [
            PublisherStatus.PUBLISHED,
            PublisherStatus.SKIPPED_OUTPUT_EXISTS,
        ]
        assert not list(shared_bif.parent.glob("*.meta")), "a Plex bundle carries no note"

        second_night: list[str] = []
        results = self._scan(mock_config_for_processing, registry, [copy, original], second_night)
        assert second_night == [], "a copy rebuilt the BIF it shares with the other copy"
        assert [r.publishers[0].status for r in results] == [PublisherStatus.SKIPPED_OUTPUT_EXISTS] * 2
        assert read_bif_metadata(str(shared_bif)).frame_count == 3


class TestPartialSuccessRetryIdempotency:
    """When one publisher succeeds and another reports SKIPPED_NOT_INDEXED,
    the retry must NOT re-run FFmpeg or re-publish for the
    already-succeeded publisher. The contract is enforced by the
    skip-if-exists short-circuit at multi_server's per-publisher loop:
    output paths exist + ``outputs_fresh_for_source`` returns True →
    publisher returns SKIPPED_OUTPUT_EXISTS without touching disk.

    The plan called this out as a load-bearing contract for the
    retry-queue path: the retry callback re-invokes
    ``process_canonical_path`` on the same canonical path, and the
    only thing keeping it cheap is this idempotency. A regression
    where a successful publisher silently re-publishes on every retry
    would inflate FFmpeg work N× per retry attempt — invisible at the
    aggregate level since each call still returns PUBLISHED.
    """

    def test_retry_does_not_regenerate_already_published_emby_when_jellyfin_still_skipping(
        self, mock_config_for_processing, tmp_path
    ):
        """Post-adapter-flip: both Emby and Jellyfin publish on first call
        (neither needs item_id). On the retry, every publisher's output
        is on disk + .meta is fresh, so every one short-circuits with
        SKIPPED_OUTPUT_EXISTS.

        Headline assertion: ``generate_images`` is called exactly ONCE
        across both invocations. A regression that re-runs FFmpeg for
        an already-published publisher on the retry would push call_count to 2.
        """
        media_dir = tmp_path / "data" / "movies" / "PartialRetry (2024)"
        media_file = _seed_canonical_file(media_dir)
        media_root = str(tmp_path / "data" / "movies")

        registry = ServerRegistry.from_settings(
            [
                _server_config(
                    server_id="emby-1",
                    server_type=ServerType.EMBY,
                    libraries=[Library(id="1", name="Movies", remote_paths=(media_root,), enabled=True)],
                    output={"adapter": "emby_sidecar", "width": 320, "frame_interval": 10},
                ),
                _server_config(
                    server_id="jelly-1",
                    server_type=ServerType.JELLYFIN,
                    libraries=[Library(id="2", name="Movies", remote_paths=(media_root,), enabled=True)],
                    output={"adapter": "jellyfin_trickplay", "width": 320, "frame_interval": 10},
                ),
            ],
        )

        def fake_generate_images(video_file, output_folder, *args, **kwargs):
            _populate_frames(output_folder, count=4)
            return (True, 4, "h264", 1.0, 30.0, None)

        with (
            patch(
                "media_preview_generator.processing.multi_server.generate_images",
                side_effect=fake_generate_images,
            ) as gen,
            patch(
                "media_preview_generator.servers.jellyfin.JellyfinServer.trigger_refresh",
                return_value=None,
            ),
        ):
            first = process_canonical_path(
                canonical_path=str(media_file),
                registry=registry,
                config=mock_config_for_processing,
                schedule_retry_on_not_indexed=False,
            )
            # Same canonical path — simulates the retry callback firing.
            second = process_canonical_path(
                canonical_path=str(media_file),
                registry=registry,
                config=mock_config_for_processing,
                schedule_retry_on_not_indexed=False,
                retry_attempt=1,
            )

        # First call: both publishers succeed.
        first_statuses = {p.server_id: p.status for p in first.publishers}
        assert first_statuses["emby-1"] in _PUBLISHED_LIKE_STATUSES, first_statuses
        assert first_statuses["jelly-1"] in _PUBLISHED_LIKE_STATUSES, first_statuses

        # Second call (the retry): both outputs exist + fresh. Either
        # SKIPPED_OUTPUT_EXISTS (item_id resolved on this attempt) or
        # PUBLISHED_PENDING_REGISTRATION (still no item_id; retry queue
        # re-arms). Both share the load-bearing semantic this test pins:
        # neither runs FFmpeg or rewrites the output. The frame_source
        # check below catches any regression that would re-extract.
        second_statuses = {p.server_id: p.status for p in second.publishers}
        assert second_statuses["emby-1"] in (
            PublisherStatus.SKIPPED_OUTPUT_EXISTS,
            PublisherStatus.PUBLISHED_PENDING_REGISTRATION,
        ), f"Emby's already-published BIF must short-circuit on retry — got {second_statuses['emby-1']}."
        assert second_statuses["jelly-1"] in (
            PublisherStatus.SKIPPED_OUTPUT_EXISTS,
            PublisherStatus.PUBLISHED_PENDING_REGISTRATION,
        ), f"Jellyfin's already-published tiles must short-circuit on retry — got {second_statuses['jelly-1']}."

        # Headline: FFmpeg ran exactly once across both invocations.
        assert gen.call_count == 1, (
            f"FFmpeg ran {gen.call_count} times across first publish + retry; "
            "the retry must reuse already-published output, not re-extract."
        )
        # Frame-source provenance on the retry confirms the cheap path.
        for server_id in ("emby-1", "jelly-1"):
            retry_pub = next(p for p in second.publishers if p.server_id == server_id)
            assert retry_pub.frame_source == "output_existed", (
                f"Retry's {server_id} publisher reported frame_source={retry_pub.frame_source!r}; "
                "must be 'output_existed' so the Jobs UI badge says 'Already Existed'."
            )


class TestPublisherFailureModes:
    """Disk-full / EACCES scenarios — verify graceful PublisherStatus.FAILED."""

    def test_permission_denied_during_publish_returns_failed(self, mock_config_for_processing, tmp_path):
        """When the adapter's ``publish`` raises PermissionError, ``_publish_one``
        catches it (PermissionError is OSError) and reports FAILED.

        Without graceful handling the worker pool would die with an
        uncaught exception. We simulate by stubbing the EmbyBifAdapter's
        ``publish`` method to raise.
        """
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

        def fake_generate_images(video_file, output_folder, *args, **kwargs):
            _populate_frames(output_folder, count=3)
            return (True, 3, "h264", 1.0, 30.0, None)

        # Patch the underlying generate_bif call so the publish path
        # raises PermissionError. The adapter wraps generate_bif which
        # writes the .bif file; that's where EACCES would happen in
        # the real world.
        with (
            patch(
                "media_preview_generator.processing.multi_server.generate_images",
                side_effect=fake_generate_images,
            ),
            patch(
                "media_preview_generator.processing.generator.generate_bif",
                side_effect=PermissionError(13, "Permission denied", "/data/movies/Test (2024)-320-10.bif"),
            ),
        ):
            result = process_canonical_path(
                canonical_path=str(media_file),
                registry=registry,
                config=mock_config_for_processing,
            )

        # Aggregate status is FAILED because every publisher failed.
        assert result.status is MultiServerStatus.FAILED
        # The publisher row is FAILED, not PUBLISHED.
        assert len(result.publishers) == 1
        assert result.publishers[0].status is PublisherStatus.FAILED
        # The error message surfaces the PermissionError so the user
        # can diagnose. Loose match — PermissionError stringifies as
        # "[Errno 13] Permission denied: ..." on POSIX.
        assert "Permission" in result.publishers[0].message or "denied" in result.publishers[0].message

    def test_disk_full_during_publish_returns_failed(self, mock_config_for_processing, tmp_path):
        """ENOSPC (OSError errno 28) also routes to FAILED, not crash."""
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

        def fake_generate_images(video_file, output_folder, *args, **kwargs):
            _populate_frames(output_folder, count=3)
            return (True, 3, "h264", 1.0, 30.0, None)

        with (
            patch(
                "media_preview_generator.processing.multi_server.generate_images",
                side_effect=fake_generate_images,
            ),
            patch(
                "media_preview_generator.processing.generator.generate_bif",
                side_effect=OSError(28, "No space left on device", "/data/movies/Test.bif"),
            ),
        ):
            result = process_canonical_path(
                canonical_path=str(media_file),
                registry=registry,
                config=mock_config_for_processing,
            )

        assert result.status is MultiServerStatus.FAILED
        assert result.publishers[0].status is PublisherStatus.FAILED
        assert "No space" in result.publishers[0].message or "28" in result.publishers[0].message

    def test_compute_output_paths_oserror_returns_failed(self, mock_config_for_processing, tmp_path):
        """An OSError raised during ``compute_output_paths`` (e.g. by a
        Plex bundle adapter unable to query the API for the bundle hash)
        also produces FAILED, not an unhandled exception."""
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

        def fake_generate_images(video_file, output_folder, *args, **kwargs):
            _populate_frames(output_folder, count=3)
            return (True, 3, "h264", 1.0, 30.0, None)

        from media_preview_generator.output.emby_sidecar import EmbyBifAdapter

        # Patching the instance method by class works because the
        # adapter is constructed by _adapter_for_server every dispatch.
        with (
            patch(
                "media_preview_generator.processing.multi_server.generate_images",
                side_effect=fake_generate_images,
            ),
            patch.object(
                EmbyBifAdapter,
                "compute_output_paths",
                side_effect=OSError("EIO simulated"),
            ),
        ):
            result = process_canonical_path(
                canonical_path=str(media_file),
                registry=registry,
                config=mock_config_for_processing,
            )

        assert result.status is MultiServerStatus.FAILED
        assert result.publishers[0].status is PublisherStatus.FAILED


class TestNoFrames:
    def test_returns_no_frames_when_ffmpeg_produces_zero(self, mock_config_for_processing, tmp_path):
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
            return (True, 0, "h264", 0.5, 30.0, "no frames")

        with patch(
            "media_preview_generator.processing.multi_server.generate_images",
            side_effect=fake_generate_images,
        ):
            result = process_canonical_path(
                canonical_path=str(media_file),
                registry=registry,
                config=mock_config_for_processing,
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
        self, mock_config_for_processing, tmp_path, summary, message_says, second_warning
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
                "media_preview_generator.processing.multi_server.generate_images",
                return_value=(False, 0, False, 0.1, "0.0x", summary),
            ):
                result = process_canonical_path(
                    canonical_path=str(media_file), registry=registry, config=mock_config_for_processing
                )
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
        self, mock_config_for_processing, tmp_path, monkeypatch, summary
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
            "media_preview_generator.processing.multi_server.generate_images",
            return_value=(False, 0, False, 0.1, "0.0x", summary),
        ):
            process_canonical_path(canonical_path=str(media_file), registry=registry, config=mock_config_for_processing)

        assert failures.unreadable_paths(store) == {Feature.PREVIEWS: frozenset({str(media_file)})}

        store.clear_failure(Feature.PREVIEWS, str(media_file))
        failures.record_failure((Feature.PREVIEWS,), str(media_file), "x")
        with patch(
            "media_preview_generator.processing.multi_server.generate_images",
            return_value=(True, 3, "h264", 0.5, 30.0, ""),
        ):
            process_canonical_path(canonical_path=str(media_file), registry=registry, config=mock_config_for_processing)

        assert failures.unreadable_paths(store) == {}

    @pytest.mark.parametrize("keyframe_gap", [1.0, None], ids=["keyframe", "full-decode"])
    def test_ffmpegs_own_no_decoder_failure_ends_the_file_without_a_second_report(
        self, mock_config_for_processing, tmp_path, keyframe_gap
    ):
        """The real ``generate_images`` over a fake FFmpeg process: what it returns is what ends the file here."""
        from media_preview_generator.processing.generator import failure_scope
        from tests.test_processing_failure_diagnosis import (
            NO_DECODER_EXIT,
            NO_DECODER_KEYFRAME_STDERR,
            NO_DECODER_STDERR,
        )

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
            keyframe_only = "-skip_frame:v" in args
            runs.append(keyframe_only)
            kwargs["stderr"].write("\n".join(NO_DECODER_KEYFRAME_STDERR if keyframe_only else NO_DECODER_STDERR) + "\n")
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
                patch("media_preview_generator.processing.generator.MediaInfo") as mediainfo,
                patch(
                    "media_preview_generator.processing.generator._probe_max_keyframe_gap", return_value=keyframe_gap
                ),
                patch("media_preview_generator.processing.ffmpeg_runner.subprocess.Popen", side_effect=popen),
                # Asked once per process through the same Popen: the first test of a worker would meet the fake here.
                patch("media_preview_generator.utils._setpriv_checked", return_value=None),
            ):
                mediainfo.parse.return_value = MagicMock(video_tracks=[track])
                result = process_canonical_path(
                    canonical_path=str(media_file), registry=registry, config=mock_config_for_processing
                )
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
                "media_preview_generator.processing.multi_server.generate_images", side_effect=generate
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
    def test_replaced_while_generating_ends_as_replaced_by_a_newer_file(
        self, mock_config_for_processing, tmp_path, exc
    ):
        season = self._season(tmp_path)
        source = _video(season / self.OLD)

        result, records, mock_generate = self._run(
            source,
            mock_config_for_processing,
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
    def test_gone_while_generating_without_a_replacement_is_retryable_not_found(
        self, mock_config_for_processing, tmp_path, exc
    ):
        season = self._season(tmp_path)
        _video(season / "The Drop (2026) - S01E03 - Family Matters.mkv")
        source = _video(season / self.OLD)

        result, records, _ = self._run(
            source, mock_config_for_processing, tmp_path, self._vanish_then_raise(source, exc)
        )

        assert result.status is MultiServerStatus.SKIPPED_FILE_NOT_FOUND
        assert result.message == f"Source file not found: {source}"
        assert result.publishers == []
        assert [level for level, _ in records if level == "ERROR"] == []
        warnings = [message for level, message in records if level == "WARNING"]
        assert len(warnings) == 1
        assert warnings[0].startswith(f"Source video file is missing on disk: {source}.")

    @pytest.mark.parametrize("node", [False, True], ids=["app", "node"])
    def test_gone_while_ffmpeg_reports_zero_frames_ends_as_replaced(self, mock_config_for_processing, tmp_path, node):
        """The real ``generate_images`` runs over a fake FFmpeg that finds the file gone: no failure line or record.

        A node keeps both (its disk may differ from the app's); the app still ends the file as replaced.
        """
        from media_preview_generator.processing import generator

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
                patch.object(generator, "MediaInfo") as mock_mediainfo,
                patch.object(generator, "_probe_max_keyframe_gap", return_value=None),
                patch("media_preview_generator.processing.ffmpeg_runner.create_ffmpeg_runner", fake_runner),
                patch.object(generator, "is_node_mode", return_value=node),
            ):
                mock_mediainfo.parse.return_value = MagicMock(video_tracks=[MagicMock(hdr_format=None)])
                return generator.generate_images(*args, **kwargs)

        with generator.failure_scope("gone-mid-run"):
            result, records, _ = self._run(source, mock_config_for_processing, tmp_path, generate)
            recorded = generator.get_failures()
            generator.clear_failures()

        assert result.status is MultiServerStatus.SKIPPED_SOURCE_GONE
        assert result.message == f"Skipped: replaced by a newer file ({self.NEW})"
        assert len(recorded) == (1 if node else 0)
        errors = [message for level, message in records if level == "ERROR"]
        assert len(errors) == (1 if node else 0)

    @pytest.mark.parametrize("replaced", [True, False], ids=["replaced", "not-replaced"])
    def test_outcome_matches_a_file_missing_at_the_up_front_check(self, mock_config_for_processing, tmp_path, replaced):
        season = self._season(tmp_path)
        _video(season / "The Drop (2026) - S01E03 - Family Matters.mkv")
        source = _video(season / self.OLD)
        replacement = season / self.NEW if replaced else None

        during, _, _ = self._run(
            source,
            mock_config_for_processing,
            tmp_path,
            self._vanish_then_raise(source, FileNotFoundError("no such file"), replacement=replacement),
        )
        up_front, _, mock_generate = self._run(source, mock_config_for_processing, tmp_path, AssertionError)

        mock_generate.assert_not_called()
        assert during == up_front

    @pytest.mark.parametrize(
        "exc",
        [RuntimeError("ffmpeg exited 1"), FileNotFoundError("ffmpeg: no such file")],
        ids=["another-error", "file-not-found-for-something-else"],
    )
    def test_failure_with_the_file_still_on_disk_is_still_a_failure(self, mock_config_for_processing, tmp_path, exc):
        season = self._season(tmp_path)
        source = _video(season / self.OLD)
        _video(season / self.NEW)

        def generate(*_args, **_kwargs):
            raise exc

        result, records, _ = self._run(source, mock_config_for_processing, tmp_path, generate)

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
    def test_the_file_fails_naming_the_folder_and_publishes_nothing(
        self, mock_config_for_processing, tmp_path, code, said
    ):
        from media_preview_generator.processing.generator import WorkingFolderError

        season = TestSourceVanishesDuringGeneration._season(tmp_path)
        source = _video(season / TestSourceVanishesDuringGeneration.OLD)
        folder = str(tmp_path / "cache" / "frame_cache" / "frames-x")

        def generate(*_args, **_kwargs):
            raise WorkingFolderError(code, os.strerror(code), folder)

        result, records, _ = TestSourceVanishesDuringGeneration._run(
            source, mock_config_for_processing, tmp_path, generate
        )

        assert result.status is MultiServerStatus.FAILED
        assert result.message.startswith(f"Couldn't write the thumbnails: the working folder {folder} {said}")
        # The working folder is the one TMP_FOLDER seeded, so a bigger disk goes there, not at the system's temp folder.
        assert result.message.endswith(f", or mount a bigger, writable disk at {tmp_path / 'cache'}.")
        assert result.publishers == []
        assert not list((tmp_path / "tv").rglob("*.bif"))
        errors = [message for level, message in records if level == "ERROR"]
        assert errors == [f"{source}: {result.message}"], "no 'corrupt video' traceback"


class TestAdapterFactory:
    def test_picks_default_per_server_type(self):
        plex_cfg = ServerConfig(
            id="p",
            type=ServerType.PLEX,
            name="P",
            enabled=True,
            url="x",
            auth={},
            output={"plex_config_folder": "/cfg"},
        )
        adapter = _adapter_for_server(plex_cfg)
        assert adapter is not None
        assert adapter.name == "plex_bundle"

    def test_unknown_adapter_returns_none(self):
        cfg = ServerConfig(
            id="x",
            type=ServerType.PLEX,
            name="x",
            enabled=True,
            url="x",
            auth={},
            output={"adapter": "completely_made_up"},
        )
        assert _adapter_for_server(cfg) is None

    def test_plex_without_config_folder_returns_none(self):
        cfg = ServerConfig(
            id="p",
            type=ServerType.PLEX,
            name="P",
            enabled=True,
            url="x",
            auth={},
            output={"adapter": "plex_bundle"},  # missing plex_config_folder
        )
        assert _adapter_for_server(cfg) is None

    def test_jellyfin_defaults_to_media_adjacent(self):
        """A Jellyfin server with no off-media settings stays media-adjacent —
        the default behaviour every existing deployment relies on."""
        cfg = ServerConfig(id="j", type=ServerType.JELLYFIN, name="J", enabled=True, url="x", auth={}, output={})
        adapter = _adapter_for_server(cfg)
        assert adapter is not None
        assert adapter.name == "jellyfin_trickplay"
        assert adapter.needs_server_metadata() is False

    def test_jellyfin_off_media_wired_from_output(self):
        """``output.save_with_media=false`` + ``jellyfin_config_folder`` flow
        through to the adapter so it publishes into the config dir and needs
        the item GUID first."""
        cfg = ServerConfig(
            id="j",
            type=ServerType.JELLYFIN,
            name="J",
            enabled=True,
            url="x",
            auth={},
            output={
                "save_with_media": False,
                "jellyfin_config_folder": "/jellyfin-config",
                "width": 320,
            },
        )
        adapter = _adapter_for_server(cfg)
        assert adapter is not None
        assert adapter.needs_server_metadata() is True
        sheet0 = adapter.offmedia_sheet_dir(
            "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d", trickplay_root="data/trickplay", width=320
        )
        assert str(sheet0).startswith("/jellyfin-config/data/trickplay/a1/")


class TestSummariseResults:
    """Friendly per-result message text used as the file's Details column."""

    def _result(self, status, msg=""):
        from media_preview_generator.processing.multi_server import PublisherResult

        return PublisherResult(server_id="s", server_name="S", adapter_name="a", status=status, message=msg)

    def test_published_one_server_says_published_to_1(self):
        from media_preview_generator.processing.multi_server import _summarise_results

        results = [self._result(PublisherStatus.PUBLISHED)]
        assert _summarise_results(results, MultiServerStatus.PUBLISHED) == "Published to 1 server"

    def test_published_two_servers_uses_plural(self):
        from media_preview_generator.processing.multi_server import _summarise_results

        results = [self._result(PublisherStatus.PUBLISHED), self._result(PublisherStatus.PUBLISHED)]
        assert _summarise_results(results, MultiServerStatus.PUBLISHED) == "Published to 2 servers"

    def test_partial_published_shows_n_of_m(self):
        from media_preview_generator.processing.multi_server import _summarise_results

        results = [self._result(PublisherStatus.PUBLISHED), self._result(PublisherStatus.FAILED)]
        assert _summarise_results(results, MultiServerStatus.PUBLISHED) == "Published to 1 of 2 servers"

    def test_skipped_outputs_existed_uses_friendly_phrase(self):
        from media_preview_generator.processing.multi_server import _summarise_results

        results = [self._result(PublisherStatus.SKIPPED_OUTPUT_EXISTS)]
        # The old wording was "0 of 1 publisher(s) succeeded" which read
        # as failure to users — they wanted the message to match the
        # outcome chip instead.
        assert _summarise_results(results, MultiServerStatus.SKIPPED) == "Already up to date on 1 server"

    def test_skipped_not_indexed_phrasing(self):
        """User-facing message must point at media-server analysis (not us)
        and avoid the misleading "indexing" verb (Plex DOES know the file
        exists; it just hasn't completed deep media analysis yet)."""
        from media_preview_generator.processing.multi_server import _summarise_results

        results = [self._result(PublisherStatus.SKIPPED_NOT_IN_LIBRARY)]
        msg = _summarise_results(results, MultiServerStatus.SKIPPED_NOT_INDEXED)
        assert msg == "Waiting for 1 server to scan and analyze the file"
        assert "publisher" not in msg.lower()

    def test_no_publisher_jargon_in_any_branch(self):
        """User-facing message must never use the internal 'publisher' term."""
        from media_preview_generator.processing.multi_server import _summarise_results

        for ms_status, pub_status in [
            (MultiServerStatus.PUBLISHED, PublisherStatus.PUBLISHED),
            (MultiServerStatus.SKIPPED, PublisherStatus.SKIPPED_OUTPUT_EXISTS),
            (MultiServerStatus.SKIPPED_NOT_INDEXED, PublisherStatus.SKIPPED_NOT_IN_LIBRARY),
            (MultiServerStatus.FAILED, PublisherStatus.FAILED),
        ]:
            msg = _summarise_results([self._result(pub_status)], ms_status)
            assert "publisher" not in msg.lower(), f"jargon leaked for {ms_status}: {msg!r}"


class TestItemIdLookupMissIsNotAWarning:
    """A server that hasn't indexed a file yet is the expected state right after an import: every lookup of every
    attempt hits it, which flooded the log with WARNING lines. The lookup says so at INFO; the
    line that ends a retry chain is the one that warns."""

    @staticmethod
    def _lookup(found: str | None) -> list[tuple[str, str]]:
        from media_preview_generator.processing.multi_server import _resolve_item_id_for

        server = MagicMock()
        server.name = "Plex"
        server.resolve_remote_path_to_item_id.return_value = found
        records: list[tuple[str, str]] = []
        sink = logger.add(lambda m: records.append((m.record["level"].name, m.record["message"])), level="DEBUG")
        try:
            assert _resolve_item_id_for(server, "/data/tv/Show/Show - S01E01.mkv", None) == found
        finally:
            logger.remove(sink)
        server.resolve_remote_path_to_item_id.assert_called_once_with("/data/tv/Show/Show - S01E01.mkv")
        return records

    def test_miss_is_logged_at_info_not_warning(self):
        records = self._lookup(None)

        assert [level for level, _ in records if level not in ("INFO", "DEBUG")] == []
        misses = [(level, message) for level, message in records if "not found on Plex" in message]
        assert len(misses) == 1
        level, message = misses[0]
        assert level == "INFO"
        assert message.startswith("'Show - S01E01.mkv' not found on Plex (")
        assert message.endswith("Indexing may be delayed.")

    def test_hit_logs_no_miss_line(self):
        records = self._lookup("12345")

        assert [message for _, message in records if "not found on" in message] == []
        assert [level for level, _ in records if level not in ("INFO", "DEBUG")] == []


class TestItemIdResolverMemoisation:
    """Guards against a ~90 s gap from repeated item-id lookups.

    ``_make_item_id_resolver`` wraps ``_resolve_item_id_for`` with a per-
    dispatch memoisation cache so the up-to-five sub-phases of
    ``process_canonical_path`` (freshness probe, regenerate-cleanup,
    BIF-reuse probe, publish loop, not-fresh re-build) don't each pay
    for a fresh Pass-2 enumeration on Jellyfin.

    The user-facing impact of a regression: a single dispatch that should
    take 0.1 s (cached negative result) instead takes 60-90 s while the
    Jellyfin server re-walks its library 4 extra times. The bug ships as
    "the dispatcher is slow" and is brutal to diagnose without per-call
    timing logs.

    These tests pin both halves of the contract:
    * Same server, queried N times → backend hit ONCE, cache hit N-1×.
    * Different servers, each queried once → backend hit per server.
    """

    def test_same_server_queried_repeatedly_hits_backend_once(self):
        """5 calls for the same server → 1 ``_resolve_item_id_for`` call.

        Without the memoisation guard this would call the backend 5
        times. Pin the contract so a refactor that drops the cache,
        narrows the cache key, or adds a per-call short-circuit before
        the cache check is caught loudly.
        """

        from media_preview_generator.processing import multi_server as ms

        backend = MagicMock(return_value="item-42")
        with patch.object(ms, "_resolve_item_id_for", side_effect=backend):
            resolve = ms._make_item_id_resolver("/data/movies/x.mkv")

            server = MagicMock()
            server.id = "jelly-1"
            server.name = "Jellyfin"

            results = [resolve(server, hint=None) for _ in range(5)]

        assert results == ["item-42"] * 5, f"all 5 lookups must return the same cached id; got {results!r}"
        assert backend.call_count == 1, (
            f"_resolve_item_id_for must be called ONCE (cache hit on calls 2-5); "
            f"got {backend.call_count} calls — would burn 60-90s on Jellyfin per dispatch (1f09c3a class)"
        )

    def test_different_servers_each_query_their_own_backend(self):
        """3 distinct servers each queried once → 3 backend calls.

        The cache is keyed by ``server.id`` — distinct servers must NOT
        share a cache slot. A regression that flattened the cache key
        (e.g. cached only by canonical_path) would return Plex's item-id
        when the dispatcher asked Jellyfin → publish to the wrong item.
        """

        from media_preview_generator.processing import multi_server as ms

        # Distinct backend return per server so a cache mix-up surfaces
        # as the wrong id, not just a wrong call-count.
        per_server = {"plex-1": "p-99", "emby-1": "e-99", "jelly-1": "j-99"}
        backend = MagicMock(side_effect=lambda server, _path, _hint: per_server[server.id])
        with patch.object(ms, "_resolve_item_id_for", side_effect=backend):
            resolve = ms._make_item_id_resolver("/data/movies/x.mkv")

            servers = []
            for sid in ("plex-1", "emby-1", "jelly-1"):
                s = MagicMock()
                s.id = sid
                s.name = sid
                servers.append(s)

            results = [resolve(s, hint=None) for s in servers]

        assert results == ["p-99", "e-99", "j-99"], (
            f"each server must get its OWN id; cache leak would return wrong ids — got {results!r}"
        )
        assert backend.call_count == 3, f"3 distinct servers → 3 backend calls; got {backend.call_count}"

    def test_cache_remembers_none_for_not_in_library(self):
        """Negative results (None — "not in this library") MUST be cached.

        This is THE bug 1f09c3a fixed. ``_resolve_item_id_for`` returns
        None when the file isn't in the server's library — a perfectly
        valid answer for cross-vendor dispatches where Plex has the file
        but Jellyfin doesn't. Without caching the negative, the next
        sub-phase re-asks Jellyfin and pays another 30s. Pin it.
        """

        from media_preview_generator.processing import multi_server as ms

        backend = MagicMock(return_value=None)
        with patch.object(ms, "_resolve_item_id_for", side_effect=backend):
            resolve = ms._make_item_id_resolver("/data/movies/not_on_this_server.mkv")

            server = MagicMock()
            server.id = "jelly-1"
            server.name = "Jellyfin"

            results = [resolve(server, hint=None) for _ in range(4)]

        assert results == [None, None, None, None]
        assert backend.call_count == 1, (
            f"None result must be cached so sub-phases 2-N hit cache; "
            f"got {backend.call_count} backend calls — exactly the 1f09c3a regression"
        )

    def test_cache_is_per_dispatch_not_global(self):
        """Two separate ``_make_item_id_resolver`` calls (= two dispatches)
        get INDEPENDENT caches.

        The docstring promises a fresh cache per dispatch so a stale
        negative can't leak across files or jobs. Without this, a
        Jellyfin library refresh between dispatches would still see
        the cached "not in library" answer and never re-check.
        """

        from media_preview_generator.processing import multi_server as ms

        backend = MagicMock(return_value=None)
        with patch.object(ms, "_resolve_item_id_for", side_effect=backend):
            resolve_a = ms._make_item_id_resolver("/data/movies/x.mkv")
            resolve_b = ms._make_item_id_resolver("/data/movies/x.mkv")

            server = MagicMock()
            server.id = "jelly-1"
            server.name = "Jellyfin"

            resolve_a(server, hint=None)
            resolve_b(server, hint=None)

        assert backend.call_count == 2, (
            f"each new resolver instance must have its own cache; "
            f"got {backend.call_count} (cache leaked across dispatches)"
        )


class TestGpuHandOffAnnouncementNamesItsCause:
    """The INFO line announcing a CPU retry says why the GPU run was handed off: a codec, a run that stopped part-way,
    an I/O error (the video's disk or share, or the working folder: the line names both), a stall, or the GPU's decoder
    or filters. Only a codec is "a normal fallback for codecs your GPU doesn't support"."""

    @pytest.mark.parametrize(
        ("kind", "said", "not_said"),
        [
            ("codec", ["could not handle the codec"], None),
            ("stopped_part_way", ["stopped part-way"], "codec"),
            ("io_error", ["I/O error", "disk or network share", "working folder"], "codec"),
            ("stall", ["stopped making progress"], "codec"),
            ("hwaccel", ["decoder or filters"], "codec"),
        ],
    )
    def test_the_announcement_words_the_real_cause(self, mock_config_for_processing, tmp_path, kind, said, not_said):
        from media_preview_generator.processing.generator import CodecNotSupportedError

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
                    "media_preview_generator.processing.multi_server.generate_images",
                    side_effect=CodecNotSupportedError("GPU processing failed", kind=kind),
                ),
                pytest.raises(CodecNotSupportedError),
            ):
                process_canonical_path(
                    canonical_path=str(media_file), registry=registry, config=mock_config_for_processing, gpu="NVIDIA"
                )
        finally:
            logger.remove(sink)
        (announced,) = [line for line in lines if said[0] in line]
        assert all(fragment in announced for fragment in said) and str(media_file) in announced, announced
        # The worker says where the file goes next: another GPU, or its CPU (#424).
        assert "CPU" not in announced.replace("the CPU run too", ""), announced
        if not_said:
            assert not_said not in announced


class TestPlexLocalPublishing:
    @pytest.mark.parametrize("regenerate", [False, True])
    @pytest.mark.parametrize("check_only", [False, True])
    @pytest.mark.parametrize("item_hint", [None, "42"])
    def test_unindexed_file_needs_no_plex_calls(
        self, mock_config_for_processing, tmp_path, monkeypatch, regenerate, check_only, item_hint, queued_plex_refresh
    ):
        import requests

        from media_preview_generator.output.plex_bundle import PlexBundleAdapter
        from media_preview_generator.output.plex_hash import calculate_plex_hash

        media_file = _seed_canonical_file(tmp_path / "media")
        destination = tmp_path / "plex"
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
        requests_made = []

        def reject_request(*args, **kwargs):
            requests_made.append((args, kwargs))
            raise requests.ConnectionError("Plex offline")

        monkeypatch.setattr(requests.sessions.Session, "request", reject_request)

        def extract(video_file, output_folder, *args, **kwargs):
            assert video_file == str(media_file)
            _populate_frames(output_folder, count=3)
            return (True, 3, "h264", 320, 30.0, None)

        with patch("media_preview_generator.processing.multi_server.generate_images", side_effect=extract) as generate:
            result = process_canonical_path(
                canonical_path=str(media_file),
                registry=registry,
                config=mock_config_for_processing,
                regenerate=regenerate,
                check_only=check_only,
                item_id_by_server={"plex-1": item_hint} if item_hint else None,
            )
        expected = PlexBundleAdapter.bundle_bif_path(str(destination), calculate_plex_hash(str(media_file)))
        assert requests_made == []
        if check_only:
            assert result.status is MultiServerStatus.NEEDS_GENERATION
            assert not expected.exists()
            generate.assert_not_called()
            queued_plex_refresh.assert_not_called()
        else:
            plex = registry.get("plex-1")
            queued_plex_refresh.assert_called_once_with(plex, str(media_file), item_hint, library_id="1")
            assert result.status is MultiServerStatus.PUBLISHED
            assert result.publishers[0].status is PublisherStatus.PUBLISHED
            assert result.publishers[0].output_paths == [expected]
            assert result.publishers[0].plex_refresh_requested is True
            assert expected.is_file()
            assert not list(expected.parent.glob("*.meta")), "a Plex bundle carries no note"
            assert generate.call_args.args[0] == str(media_file)
            assert generate.call_args.args[4] is mock_config_for_processing
            assert generate.call_args.kwargs["cancel_check"] is None

            def rerun(*, check_only_run: bool):
                queued_plex_refresh.reset_mock()
                with patch("media_preview_generator.processing.multi_server.generate_images") as again:
                    outcome = process_canonical_path(
                        canonical_path=str(media_file),
                        registry=registry,
                        config=mock_config_for_processing,
                        check_only=check_only_run,
                        item_id_by_server={"plex-1": item_hint} if item_hint else None,
                    )
                again.assert_not_called()
                assert outcome.status is MultiServerStatus.SKIPPED
                return outcome

            # The BIF is skipped with no note on disk; Plex is asked to analyze only when it shows no previews.
            for check_only_run in (True, False):
                with patch.object(PlexServer, "unshown_item", return_value="77") as unshown:
                    outcome = rerun(check_only_run=check_only_run)
                unshown.assert_called_once_with(str(media_file), item_hint)
                queued_plex_refresh.assert_called_once_with(plex, str(media_file), "77", library_id="1", quiet=True)
                assert outcome.publishers[0].plex_refresh_requested is True
                with patch.object(PlexServer, "unshown_item", return_value=None):
                    outcome = rerun(check_only_run=check_only_run)
                queued_plex_refresh.assert_not_called()
                assert outcome.publishers[0].plex_refresh_requested is False
                # A file already queued for, or given, an Analyze since the app started isn't asked about again.
                with (
                    patch(
                        "media_preview_generator.processing.multi_server.plex_refresh_asked", return_value=True
                    ) as asked,
                    patch.object(PlexServer, "unshown_item", return_value="77") as unshown,
                ):
                    outcome = rerun(check_only_run=check_only_run)
                unshown.assert_called_once_with(str(media_file), item_hint)
                asked.assert_called_once_with("plex-1", str(media_file), "77")
                queued_plex_refresh.assert_not_called()
                assert outcome.publishers[0].plex_refresh_requested is False

    def test_source_replaced_during_extraction_is_not_published(self, mock_config_for_processing, tmp_path):
        from media_preview_generator.processing.frame_cache import get_frame_cache

        media_file = _seed_canonical_file(tmp_path / "media")
        destination = tmp_path / "plex"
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

        def extract(video_file, output_folder, *args, **kwargs):
            _populate_frames(output_folder, count=3)
            media_file.write_bytes(b"replacement video contents")
            return (True, 3, "h264", 320, 30.0, None)

        with patch("media_preview_generator.processing.multi_server.generate_images", side_effect=extract):
            result = process_canonical_path(
                canonical_path=str(media_file),
                registry=registry,
                config=mock_config_for_processing,
            )
        assert result.status is MultiServerStatus.FAILED
        assert "Source file changed" in result.message
        assert not list(destination.rglob("*.bif"))
        from media_preview_generator.processing.multi_server import _frame_extraction_key

        assert (
            get_frame_cache().get(str(media_file), extraction_key=_frame_extraction_key(mock_config_for_processing))
            is None
        )


class TestSourceChangesMidRun:
    """A hard link, chmod or *arr re-import mid-run moves only the change time; a real change still stops the run."""

    @staticmethod
    def _run(tmp_path, config, monkeypatch, change, when):
        import requests

        from media_preview_generator.output.plex_bundle import PlexBundleAdapter

        media_file = _seed_canonical_file(tmp_path / "media")
        destination = tmp_path / "plex"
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
            return (True, 3, "h264", 320, 30.0, None)

        # Output paths are also resolved before extraction, for the freshness check; only the publish-time ones count.
        for method, stage in (("compute_output_paths", "resolving"), ("publish", "publishing")):
            real = getattr(PlexBundleAdapter, method)

            def after(self, *args, _real=real, _stage=stage, **kwargs):
                result = _real(self, *args, **kwargs)
                if when == _stage and extracted:
                    change_once()
                return result

            monkeypatch.setattr(PlexBundleAdapter, method, after)

        with patch("media_preview_generator.processing.multi_server.generate_images", side_effect=extract):
            result = process_canonical_path(canonical_path=str(media_file), registry=registry, config=config)
        assert changes == [when]
        return result

    @pytest.mark.parametrize("when", ["extracting", "resolving", "publishing"])
    @pytest.mark.parametrize("how", CTIME_ONLY_CHANGES)
    def test_metadata_only_change_still_publishes(
        self, mock_config_for_processing, tmp_path, monkeypatch, queued_plex_refresh, how, when
    ):
        result = self._run(
            tmp_path, mock_config_for_processing, monkeypatch, lambda path: change_ctime_only(path, how), when
        )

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
        self, mock_config_for_processing, tmp_path, monkeypatch, queued_plex_refresh, how, when, message
    ):
        result = self._run(
            tmp_path, mock_config_for_processing, monkeypatch, lambda path: change_source(path, how), when
        )

        assert result.status is MultiServerStatus.FAILED
        assert message in " ".join([result.message or "", *(p.message or "" for p in result.publishers)])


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
    def test_next_run_makes_the_preview_again(
        self, mock_config_for_processing, tmp_path, monkeypatch, server_type, output
    ):
        media_file = _seed_canonical_file(tmp_path / "media")
        if output.get("save_with_media") is False:
            output = {**output, "jellyfin_config_folder": str(tmp_path / "jellyfin")}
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
            return (True, 3, "h264", 320, 30.0, None)

        def run():
            with patch("media_preview_generator.processing.multi_server.generate_images", side_effect=extract):
                return process_canonical_path(
                    canonical_path=str(media_file),
                    registry=registry,
                    config=mock_config_for_processing,
                    item_id_by_server={"srv-1": "0123456789abcdef0123456789abcdef"},
                    use_frame_cache=False,
                )

        first = run()
        assert first.status is MultiServerStatus.FAILED
        assert "Source file changed while publishing previews" in first.publishers[0].message
        assert first.publishers[0].output_paths[0].exists()

        second = run()
        assert len(extracted) == 2
        assert second.publishers[0].status is PublisherStatus.PUBLISHED, second.message


class TestOnARemoteNode:
    """A worker placed on a node gets its frames from the node; publishing still happens here."""

    @staticmethod
    def _registry(tmp_path: Path) -> ServerRegistry:
        movies = str(tmp_path / "data" / "movies")
        return ServerRegistry.from_settings(
            [
                _server_config(
                    server_id="emby-1",
                    server_type=ServerType.EMBY,
                    libraries=[Library(id="1", name="Movies", remote_paths=(movies,), enabled=True)],
                    output={"adapter": "emby_sidecar", "width": 320, "frame_interval": 10},
                )
            ],
        )

    def test_frames_come_from_the_node_and_the_bif_is_published_here(self, mock_config_for_processing, tmp_path):
        from media_preview_generator.nodes import protocol, remote_ops
        from media_preview_generator.nodes.executor import Placement, placed_on

        media_dir = tmp_path / "data" / "movies" / "Test (2024)"
        media_file = _seed_canonical_file(media_dir)
        calls = []

        def run_on_node(op, app_path, params, *, gpu, artifact_to, **kwargs):
            calls.append((op, app_path, gpu))
            _populate_frames(artifact_to, count=5)
            return {"generate_images": [True, 5, False, 1.0, "1.0x", None], "failures": [], "slow_path": False}

        with (
            patch.object(remote_ops, "run_on_node", side_effect=run_on_node),
            patch("media_preview_generator.processing.multi_server.generate_images") as local,
            placed_on(Placement("n1", "NAS")),
        ):
            result = process_canonical_path(
                canonical_path=str(media_file), registry=self._registry(tmp_path), config=mock_config_for_processing
            )

        assert result.status is MultiServerStatus.PUBLISHED
        assert result.frame_count == 5
        local.assert_not_called()
        assert calls == [(protocol.OP_PREVIEW_FRAMES, str(media_file), None)]
        assert (media_dir / "Test (2024)-320-10.bif").exists()

    @pytest.mark.parametrize("not_visible", [False, True], ids=["node-gone", "file-not-visible"])
    def test_a_node_handing_the_file_back_reaches_the_worker_instead_of_failing_it(
        self, mock_config_for_processing, tmp_path, not_visible
    ):
        from media_preview_generator.nodes import remote_ops
        from media_preview_generator.nodes.executor import (
            FileNotVisibleError,
            NodeUnavailableError,
            Placement,
            placed_on,
        )

        media_file = _seed_canonical_file(tmp_path / "data" / "movies" / "Test (2024)")
        exc = (
            FileNotVisibleError("n1", "NAS", "missing", "not under any mapping")
            if not_visible
            else NodeUnavailableError("n1", "NAS", "NAS stopped answering")
        )

        with (
            patch.object(remote_ops, "run_on_node", side_effect=exc),
            placed_on(Placement("n1", "NAS")),
            pytest.raises(type(exc)),
        ):
            process_canonical_path(
                canonical_path=str(media_file), registry=self._registry(tmp_path), config=mock_config_for_processing
            )


def test_a_full_plex_queue_holds_a_new_previews_refresh_for_the_scheduler(monkeypatch):
    from media_preview_generator.processing import multi_server

    plex = SimpleNamespace(id="plex-1", name="Plex", type=multi_server.ServerType.PLEX)
    monkeypatch.setattr(multi_server, "_plex_library_id", lambda *_a: "7")
    monkeypatch.setattr(multi_server, "_log_held_refresh", lambda *_a: None)
    monkeypatch.setattr(multi_server, "enqueue_plex_refresh", lambda *_a, **_k: False)
    hold = MagicMock()
    monkeypatch.setattr(multi_server.plex_held_rereads, "hold", hold)

    assert multi_server._refresh_after_publish(plex, "42", "/media/a.mkv", None, new_output=True) is True

    hold.assert_called_once_with("plex-1", "/media/a.mkv", item_id="42", library_id="7")


@pytest.mark.parametrize(
    ("held", "queued", "window_closed"),
    [(False, True, False), (False, False, False), (True, True, False), (False, True, True), (False, False, True)],
)
def test_a_catch_up_refresh_respects_the_hold_and_is_held_when_the_queue_is_full(
    monkeypatch, loguru_caplog, held, queued, window_closed
):
    """A file already waiting for Plex's maintenance window isn't asked about again, but its chapters still wait for
    that Analyze; a catch-up the full queue turns away is held too, or a folder of copies stays unshown."""
    from media_preview_generator.processing import multi_server

    plex = SimpleNamespace(
        id="plex-1", name="Plex", type=multi_server.ServerType.PLEX, unshown_item=MagicMock(return_value="42")
    )
    monkeypatch.setattr(multi_server, "_plex_library_id", lambda *_a: "7")
    monkeypatch.setattr(multi_server, "plex_refresh_asked", lambda *_a: False)
    monkeypatch.setattr(multi_server.plex_held_rereads, "is_held", MagicMock(return_value=held))
    enqueue = MagicMock(return_value=queued)
    monkeypatch.setattr(multi_server, "enqueue_plex_refresh", enqueue)
    hold = MagicMock()
    monkeypatch.setattr(multi_server.plex_held_rereads, "hold", hold)
    log_held = MagicMock(return_value=window_closed)
    monkeypatch.setattr(multi_server, "_log_held_refresh", log_held)

    requested = multi_server._refresh_after_publish(plex, None, "/media/a.mkv", None)

    multi_server.plex_held_rereads.is_held.assert_called_once_with("plex-1", "/media/a.mkv")
    asking = [r for r in loguru_caplog.records if "asking it to re-read the file" in r.getMessage()]
    if held:
        enqueue.assert_not_called()
    else:
        enqueue.assert_called_once_with(plex, "/media/a.mkv", "42", library_id="7", quiet=True)
    # A re-read that waits for the window says so instead of claiming Plex is being asked now.
    assert len(asking) == (1 if queued and not held and not window_closed else 0)
    assert requested is True
    if queued or held:
        hold.assert_not_called()
    else:
        hold.assert_called_once_with("plex-1", "/media/a.mkv", item_id="42", library_id="7")
    # A file turned away also says when it is the maintenance window it waits for.
    assert log_held.call_count == (0 if held else 1)


class TestPlexBundleNeedsNoNote:
    """A Plex bundle's path is a hash of the file's content, so it is current wherever it exists; Emby and Jellyfin
    outputs still need a note recording the source they were made from."""

    @staticmethod
    def _plex_server():
        server = MagicMock()
        server.type = ServerType.PLEX
        server.id = "plex-1"
        server.name = "Plex"
        return server

    @staticmethod
    def _bundle(media_file: Path, frame_dir: Path, **kwargs):
        from media_preview_generator.output import BifBundle

        _populate_frames(frame_dir, count=3, real_images=False)
        return BifBundle(
            canonical_path=str(media_file), frame_dir=frame_dir, bif_path=None, frame_interval=10, width=320,
            height=180, frame_count=3, **kwargs,
        )  # fmt: skip

    @pytest.mark.parametrize(
        ("adapter_name", "expected_after_replacement"), [("plex", True), ("emby", False)], ids=["plex", "emby"]
    )
    def test_only_the_plex_bundle_is_fresh_without_a_matching_note(
        self, tmp_path, adapter_name, expected_after_replacement
    ):
        from media_preview_generator.output import EmbyBifAdapter, PlexBundleAdapter
        from media_preview_generator.output.journal import write_meta
        from media_preview_generator.processing.multi_server import _outputs_fresh

        media_file = _seed_canonical_file(tmp_path / "media")
        adapter = PlexBundleAdapter(str(tmp_path / "plexcfg"), 10) if adapter_name == "plex" else EmbyBifAdapter()
        output = tmp_path / "out.bif"
        output.write_bytes(b"bif")
        write_meta([output], str(media_file))
        media_file.write_bytes(b"a different, longer replacement")

        assert _outputs_fresh(adapter, [output], str(media_file)) is expected_after_replacement
        output.write_bytes(b"")
        assert _outputs_fresh(adapter, [output], str(media_file)) is False
        assert _outputs_fresh(adapter, [], str(media_file)) is False

    def test_publishing_a_bundle_writes_no_note_and_removes_one_an_older_version_left(self, tmp_path):
        from media_preview_generator.output import PlexBundleAdapter
        from media_preview_generator.output.journal import _meta_path_for
        from media_preview_generator.processing.multi_server import _publish_one

        media_file = _seed_canonical_file(tmp_path / "media")
        adapter = PlexBundleAdapter(str(tmp_path / "plexcfg"), 10)
        bundle = self._bundle(media_file, tmp_path / "frames")
        (output,) = adapter.compute_output_paths(bundle, None, None)
        output.parent.mkdir(parents=True)
        _meta_path_for(output).write_text("{}")

        result = _publish_one(self._plex_server(), adapter, bundle, "42", skip_if_exists=False)

        assert result.status is PublisherStatus.PUBLISHED
        assert output.stat().st_size > 0
        assert not _meta_path_for(output).exists()

    @pytest.mark.parametrize("existing", [False, True], ids=["new", "replaced"])
    def test_replacing_a_plex_preview_warns_that_plex_may_need_a_restart(self, tmp_path, loguru_caplog, existing):
        """Plex keeps a viewed preview's frame layout in memory and never re-reads a rewritten file (#414)."""
        from media_preview_generator.output import PlexBundleAdapter
        from media_preview_generator.processing.multi_server import _publish_one

        media_file = _seed_canonical_file(tmp_path / "media")
        adapter = PlexBundleAdapter(str(tmp_path / "plexcfg"), 10)
        bundle = self._bundle(media_file, tmp_path / "frames")
        (output,) = adapter.compute_output_paths(bundle, None, None)
        if existing:
            output.parent.mkdir(parents=True)
            output.write_bytes(b"old preview")

        result = _publish_one(self._plex_server(), adapter, bundle, "42", skip_if_exists=False)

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
        from media_preview_generator.processing.multi_server import _publish_one

        media_file = _seed_canonical_file(tmp_path / "media")
        adapter = PlexBundleAdapter(str(tmp_path / "plexcfg"), 10)
        bundle = self._bundle(media_file, tmp_path / "frames")
        (output,) = adapter.compute_output_paths(bundle, None, None)
        output.parent.mkdir(parents=True)
        output.write_bytes(b"existing preview")
        server = self._plex_server()
        type(server)._trigger_item_refresh = PlexServer._trigger_item_refresh
        server.unshown_item.return_value = unshown

        with (
            patch("media_preview_generator.processing.multi_server.plex_refresh_asked", return_value=False),
            patch(
                "media_preview_generator.processing.multi_server.enqueue_plex_refresh", return_value=queued
            ) as enqueue,
        ):
            result = _publish_one(server, adapter, bundle, item_id, skip_if_exists=True)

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
        from media_preview_generator.output.journal import _meta_path_for, outputs_fresh_for_source
        from media_preview_generator.processing.multi_server import _publish_one

        media_file = _seed_canonical_file(tmp_path / "media")
        adapter = EmbyBifAdapter()
        bundle = self._bundle(media_file, tmp_path / "frames")
        (output,) = adapter.compute_output_paths(bundle, None, None)
        server = MagicMock()
        server.type = ServerType.EMBY

        result = _publish_one(server, adapter, bundle, "e1", skip_if_exists=False)

        assert result.status is PublisherStatus.PUBLISHED
        assert _meta_path_for(output).exists()
        assert outputs_fresh_for_source([output], str(media_file), require_source_fingerprint=True)


class TestBifReuseHashesTheFileItself:
    """Plex's stored hash is stale after a same-size replacement until Plex rescans, so a BIF is reused for another
    server only from the path the file's own content gives."""

    @staticmethod
    def _reuse(tmp_path, media_file: Path, server_hash: str):
        from media_preview_generator.output import BifBundle, PlexBundleAdapter
        from media_preview_generator.processing.multi_server import _try_reuse_existing_bif

        server = MagicMock()
        server.name = "Plex"
        server.get_bundle_parts.return_value = [(server_hash, str(media_file), media_file.stat().st_size)]
        adapter = PlexBundleAdapter(str(tmp_path / "plexcfg"), 10)

        def probe() -> BifBundle:
            return BifBundle(
                canonical_path=str(media_file), frame_dir=Path(os.devnull), bif_path=None, frame_interval=10,
                width=320, height=180, frame_count=0, trust_server_hash=True,
            )  # fmt: skip

        recovered = _try_reuse_existing_bif(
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
        from tests.conftest import write_bif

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
        from tests.conftest import write_bif

        media_file = _seed_canonical_file(tmp_path / "media")
        own = calculate_plex_hash(str(media_file))
        bif = PlexBundleAdapter.bundle_bif_path(str(tmp_path / "plexcfg"), own)
        write_bif(bif, frames=3)
        assert not list(bif.parent.glob("*.meta"))

        recovered, _ = self._reuse(tmp_path, media_file, "ab" * 20)

        assert recovered == 3
