"""Finding a file that is missing, moved to another mount, folder or disk, or replaced."""

from __future__ import annotations

import io
from pathlib import Path
from unittest.mock import patch

import pytest
from PIL import Image

from media_preview_generator.processing.multi_server import process_canonical_path
from media_preview_generator.processing.publish_results import MultiServerStatus, PublisherStatus
from media_preview_generator.servers import (
    Library,
    ServerRegistry,
    ServerType,
)
from media_preview_generator.utils import VIDEO_EXTENSIONS
from tests.conftest import write_bif
from tests.helpers.multi_server import plex_config_folder
from tests.helpers.multi_server import seed_canonical_file as _seed_canonical_file
from tests.helpers.multi_server import server_config as _server_config
from tests.helpers.process_file import _emby_registry, _fake_extract, _video


class TestSiblingMountProbe:
    """When Plex's indexed path is stale (a post-import script moved the file to a sibling disk), the other configured
    local mounts are probed before the source is declared missing: a retry of the stale path would fail every time."""

    def test_finds_file_at_sibling_mount_when_canonical_stale(self, mock_config, tmp_path):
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
            output={
                "adapter": "plex_bundle",
                "plex_config_folder": str(plex_config_folder(tmp_path / "plex")),
            },
        )
        cfg_dict["path_mappings"] = [
            {"plex_prefix": str(tmp_path / "live"), "local_prefix": str(tmp_path / "live")},
            {"plex_prefix": str(tmp_path / "stale"), "local_prefix": str(tmp_path / "stale")},
        ]
        registry = ServerRegistry.from_settings([cfg_dict])
        with patch(
            "media_preview_generator.processing.preview_frames.generate_images", side_effect=_fake_extract(3)
        ) as generate:
            result = process_canonical_path(
                canonical_path=stale_path,
                registry=registry,
                config=mock_config,
            )

        assert generate.call_args.args[0] == str(live_file)
        assert result.canonical_path == str(live_file)
        assert result.status is MultiServerStatus.PUBLISHED, result.message
        assert [(p.server_id, p.status) for p in result.publishers] == [("plex-1", PublisherStatus.PUBLISHED)]

    def test_sibling_rebind_re_resolves_publishers_for_new_disk(self, mock_config, tmp_path):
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

        with patch(
            "media_preview_generator.processing.preview_frames.generate_images",
            side_effect=_fake_extract(3),
        ):
            result = process_canonical_path(
                canonical_path=stale_path,
                registry=registry,
                config=mock_config,
            )

        # The rebound canonical_path is the live one.
        assert result.canonical_path == str(live_file)

        # The headline contract: Emby is now in the publisher list
        # (because its library covers the rebound /live path), and
        # Plex is NOT (because its library covers /stale only).
        # Without re-resolving owners for the rebound path the publisher list built from /stale/Movies/X.mkv would
        # hold only Plex, and Emby's publish would be silently lost.
        publisher_ids = {p.server_id for p in result.publishers}
        assert "emby-1" in publisher_ids, (
            f"Emby owns the rebound /live path but was missing from publishers — "
            f"publisher_ids={publisher_ids!r}, "
            f"result.canonical_path={result.canonical_path!r}"
        )
        assert "plex-1" not in publisher_ids, (
            f"Plex's library covered /stale only — after rebind it shouldn't be "
            f"in publishers. publisher_ids={publisher_ids!r}"
        )


class TestSourceMissing:
    def test_returns_skipped_file_not_found_when_source_file_missing(self, mock_config, tmp_path):
        """Source-missing → SKIPPED_FILE_NOT_FOUND, NOT FAILED.

        The webhook retry in job_runner.py fires on outcome 'skipped_file_not_found'; FAILED would map to 'failed' and
        never retry. A file missing right after a webhook is the case retry exists for (Sonarr and Radarr often fire at
        download start, while the file is still being copied).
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
            config=mock_config,
        )
        assert result.status is MultiServerStatus.SKIPPED_FILE_NOT_FOUND, (
            f"got {result.status} — webhook retry only fires on SKIPPED_FILE_NOT_FOUND; "
            "FAILED would silently disable retry for the most-common-retry case (mid-copy webhooks)"
        )
        assert "not found" in result.message.lower()

    def test_directory_path_reports_folder_not_missing_file(self, mock_config, tmp_path, loguru_caplog):
        """A folder reaching the worker is reported as a folder, NOT as a
        missing file with a retry.

        Folders are normally expanded into their video files in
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
            config=mock_config,
        )
        assert result.status is MultiServerStatus.NO_FRAMES, (
            f"got {result.status} — a folder must not be classified as a retryable missing file"
        )
        assert "folder" in result.message.lower()
        warning = next(r.getMessage() for r in loguru_caplog.records if "folder with no video files" in r.getMessage())
        looked_for = warning.split("(looked for ", 1)[1].split(")", 1)[0].split(", ")
        assert sorted(looked_for) == sorted(VIDEO_EXTENSIONS), "the message must list what a folder job looks for"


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
        with patch("media_preview_generator.processing.preview_frames.generate_images") as mock_ffmpeg:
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
    def test_episode_replaced_by_same_episode_file_is_source_gone(self, mock_config, tmp_path, check_only, kind):
        root = self._tv_root(tmp_path)
        season = root / "Slow Horses (2022)" / "Season 06"
        _video(season / "Slow Horses (2022) - S06E01 - Last Stop.mkv")
        _video(season / "Slow Horses (2022) - S06E02 - Old Scores.mkv")
        stale = season / "Slow Horses (2022) - S06E02 - Old Scores-CAKES.mkv"

        result = self._run(stale, _emby_registry(root, kind=kind), mock_config, check_only=check_only)

        assert result.status is MultiServerStatus.SKIPPED_SOURCE_GONE
        assert result.status.value == "skipped_source_gone"
        assert result.message == "Skipped: replaced by a newer file (Slow Horses (2022) - S06E02 - Old Scores.mkv)"
        assert result.canonical_path == str(stale)
        assert result.publishers == []

    @pytest.mark.parametrize("extension", [".flv", ".m2ts", ".mpg", ".webm"])
    def test_a_replacement_of_any_video_format_is_named(self, mock_config, tmp_path, extension):
        root = self._tv_root(tmp_path)
        season = root / "Slow Horses (2022)" / "Season 06"
        _video(season / f"Slow Horses (2022) - S06E02{extension}")
        stale = season / "Slow Horses (2022) - S06E02-CAKES.mkv"

        result = self._run(stale, _emby_registry(root), mock_config)

        assert result.status is MultiServerStatus.SKIPPED_SOURCE_GONE
        assert result.message == f"Skipped: replaced by a newer file (Slow Horses (2022) - S06E02{extension})"

    def test_newest_of_several_same_episode_files_is_named(self, mock_config, tmp_path):
        root = self._tv_root(tmp_path)
        season = root / "Show (2020)" / "Season 01"
        _video(season / "Show (2020) - S01E05 - A.mkv", mtime=1_000_000)
        _video(season / "Show (2020) - S01E05 - B.mkv", mtime=3_000_000)
        _video(season / "Show (2020) - S01E05 - C.mkv", mtime=2_000_000)
        stale = season / "Show (2020) - S01E05 - Old.mkv"

        result = self._run(stale, _emby_registry(root), mock_config)

        assert result.status is MultiServerStatus.SKIPPED_SOURCE_GONE
        assert result.message == "Skipped: replaced by a newer file (Show (2020) - S01E05 - B.mkv)"

    @pytest.mark.parametrize("sep", ["-", ".", "_"])
    def test_date_named_episode_replaced_by_same_air_date_file_is_source_gone(self, mock_config, tmp_path, sep):
        root = self._tv_root(tmp_path)
        season = root / "Dateline NBC (1992)" / "Season 2026"
        date = sep.join(["2026", "10", "09"])
        _video(season / "Dateline NBC (1992) - 2026-10-08 - Other [WEBDL-1080p]-GRP.mkv")
        _video(season / f"Dateline NBC (1992) - {date} - Heartless [PCOK][WEBDL-1080p]-RAWR.mkv")
        stale = season / "Dateline NBC (1992) - 2026-10-09 - Heartless [WEBDL-1080p]-EDITH.mkv"

        result = self._run(stale, _emby_registry(root), mock_config)

        assert result.status is MultiServerStatus.SKIPPED_SOURCE_GONE
        assert result.message == (
            f"Skipped: replaced by a newer file (Dateline NBC (1992) - {date} - Heartless [PCOK][WEBDL-1080p]-RAWR.mkv)"
        )

    def test_untitled_date_named_episode_replaced_by_the_one_video_of_that_date(self, mock_config, tmp_path):
        root = self._tv_root(tmp_path)
        season = root / "Daily Show" / "Season 2026"
        _video(season / "Daily Show - 2026-10-08-GRP.mkv")
        _video(season / "Daily Show - 2026-10-09 [WEBDL-1080p]-RAWR.mkv")
        stale = season / "Daily Show - 2026-10-09-EDITH.mkv"

        result = self._run(stale, _emby_registry(root), mock_config)

        assert result.status is MultiServerStatus.SKIPPED_SOURCE_GONE
        assert result.message == "Skipped: replaced by a newer file (Daily Show - 2026-10-09 [WEBDL-1080p]-RAWR.mkv)"

    @pytest.mark.parametrize("kind", ["movies", "movie"], ids=["emby-movies", "plex-movie"])
    def test_movie_replaced_by_the_one_other_video_in_its_folder_is_source_gone(self, mock_config, tmp_path, kind):
        root = self._movies_root(tmp_path)
        folder = root / "Film (2021)"
        _video(folder / "Film (2021) - 2160p.mkv")
        _video(folder / "Film (2021)-trailer.mkv")
        (folder / "Film (2021) - 2160p.srt").write_text("subs")
        stale = folder / "Film (2021) - 1080p-GRP.mkv"

        result = self._run(stale, _emby_registry(root, kind=kind), mock_config)

        assert result.status is MultiServerStatus.SKIPPED_SOURCE_GONE
        assert result.message == "Skipped: replaced by a newer file (Film (2021) - 2160p.mkv)"

    @pytest.mark.parametrize("kind", [None, "tvshows", "mixed"], ids=["unknown-kind", "tv", "mixed"])
    def test_one_other_video_outside_a_movie_library_still_retries(self, mock_config, tmp_path, kind):
        """The one-other-video rule only holds in a movie library; elsewhere it could be the next episode."""
        root = self._movies_root(tmp_path)
        folder = root / "Film (2021)"
        _video(folder / "Film (2021) - 2160p.mkv")
        stale = folder / "Film (2021) - 1080p-GRP.mkv"

        self._assert_retries(self._run(stale, _emby_registry(root, kind=kind), mock_config), stale)

    @pytest.mark.parametrize(
        ("on_disk", "in_webhook"),
        [
            ("Amélie (2001).mkv", "Amélie (2001).mkv"),
            ("amélie (2001).mkv", "Amélie (2001).mkv"),
        ],
        ids=["nfd-on-disk-nfc-in-webhook", "case-only"],
    )
    def test_same_name_spelled_differently_still_retries(self, mock_config, tmp_path, on_disk, in_webhook):
        """The file that's there is the webhook's own file under another spelling of its name, not a replacement."""
        root = self._movies_root(tmp_path)
        folder = root / "Amelie (2001)"
        _video(folder / on_disk)
        missing = folder / in_webhook

        self._assert_retries(self._run(missing, _emby_registry(root, kind="movies"), mock_config), missing)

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
        self, mock_config, tmp_path, library, kind, on_disk, missing
    ):
        root = self._tv_root(tmp_path) if library == "tv" else self._movies_root(tmp_path)
        for relative in on_disk:
            _video(root / relative)
        missing_path = root / missing

        result = self._run(missing_path, _emby_registry(root, kind=kind), mock_config)

        self._assert_retries(result, missing_path)

    def test_path_with_dot_dot_still_retries(self, mock_config, tmp_path):
        root = self._tv_root(tmp_path)
        season = root / "Slow Horses (2022)" / "Season 06"
        _video(season / "Slow Horses (2022) - S06E02 - Old Scores.mkv")
        stale = f"{season}/../Season 06/Slow Horses (2022) - S06E02 - Old Scores-CAKES.mkv"

        self._assert_retries(self._run(stale, _emby_registry(root), mock_config), stale)

    def test_file_directly_in_the_library_folder_still_retries(self, mock_config, tmp_path):
        root = tmp_path / "movies"
        _video(root / "Film (2021) - 2160p.mkv")
        missing = root / "Film (2021) - 1080p.mkv"

        self._assert_retries(self._run(missing, _emby_registry(root, kind="movies"), mock_config), missing)

    def test_empty_mapped_mount_still_retries(self, mock_config, tmp_path):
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

        self._assert_retries(self._run(missing, registry, mock_config), missing)

    def test_empty_library_folder_on_a_mapped_mount_still_retries(self, mock_config, tmp_path):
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

        self._assert_retries(self._run(missing, registry, mock_config), missing)

    def test_missing_mount_root_still_retries(self, mock_config, tmp_path):
        root = tmp_path / "not-mounted"
        missing = root / "Super Duper Bunny League (2022)" / "Season 01" / "Super Duper Bunny League - S01E03.mkv"

        self._assert_retries(self._run(missing, _emby_registry(root), mock_config), missing)

    def _replaced_episode(self, tmp_path: Path) -> tuple[Path, Path]:
        root = self._tv_root(tmp_path)
        season = root / "Slow Horses (2022)" / "Season 06"
        _video(season / "Slow Horses (2022) - S06E02 - Old Scores.mkv")
        return root, season / "Slow Horses (2022) - S06E02 - Old Scores-CAKES.mkv"

    def test_no_library_folders_found_still_retries(self, mock_config, tmp_path):
        root, stale = self._replaced_episode(tmp_path)
        registry = _emby_registry(root)

        with patch("media_preview_generator.processing.preview_sources.disk_roots", return_value=()) as mock_roots:
            result = self._run(stale, registry, mock_config)

        self._assert_retries(result, stale)
        assert mock_roots.call_args.args == (str(stale), registry.configs())

    def test_library_folders_unreadable_still_retries(self, mock_config, tmp_path):
        root, stale = self._replaced_episode(tmp_path)

        with patch(
            "media_preview_generator.processing.preview_sources.disk_roots", side_effect=RuntimeError("bad config")
        ):
            result = self._run(stale, _emby_registry(root), mock_config)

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
        from media_preview_generator.processing.preview_sources import _replacement_video

        root = self._tv_root(tmp_path)
        show = root / "Show (2020)"
        _video(show / "Season 01" / "Show (2020) - S01E05 - New.mkv")

        found = _replacement_video(
            str(show / "Show (2020) - S01E05 - Old.mkv"), movie_library=False, library_roots=[str(root)]
        )

        assert found == "Show (2020) - S01E05 - New.mkv"

    def test_replacement_in_the_series_root_when_the_missing_file_was_in_a_season_folder(self, mock_config, tmp_path):
        root = self._tv_root(tmp_path)
        show = root / "Show (2020)"
        _video(show / "Season 01" / "Show (2020) - S01E01 - Other.mkv")
        _video(show / "Show (2020) - S01E05 - New.mkv")
        missing = show / "Season 01" / "Show (2020) - S01E05 - Old.mkv"

        result = self._run(missing, _emby_registry(root), mock_config)

        assert result.status is MultiServerStatus.SKIPPED_SOURCE_GONE
        assert result.message == "Skipped: replaced by a newer file (Show (2020) - S01E05 - New.mkv)"

    @pytest.mark.parametrize("season_folder", ["S01", "Staffel 1"])
    def test_every_season_folder_name_is_searched_from_and_into(self, tmp_path, season_folder):
        from media_preview_generator.processing.preview_sources import _replacement_video

        root = self._tv_root(tmp_path)
        show = root / "Show (2020)"
        _video(show / season_folder / "Show (2020) - S01E05 - Season.mkv")
        _video(show / "Show (2020) - S01E06 - Series.mkv")

        def found(missing: Path) -> str | None:
            return _replacement_video(str(missing), movie_library=False, library_roots=[str(root)])

        assert found(show / "Show (2020) - S01E05 - Old.mkv") == "Show (2020) - S01E05 - Season.mkv"
        assert found(show / season_folder / "Show (2020) - S01E06 - Old.mkv") == "Show (2020) - S01E06 - Series.mkv"

    def test_never_searches_above_a_library_folder(self, tmp_path):
        from media_preview_generator.processing.preview_sources import _episode_search_folders, _replacement_video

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
        from media_preview_generator.processing.preview_sources import _replacement_video

        root = self._tv_root(tmp_path)
        show = root / "Show (2020)"
        _video(show / "Show (2020) - S01E05 - Old-sample.mkv")
        missing = show / "Season 01" / "Show (2020) - S01E05 - Old.mkv"
        missing.parent.mkdir(parents=True)

        assert _replacement_video(str(missing), movie_library=False, library_roots=[str(root)]) is None

    def test_a_dated_extra_in_another_folder_is_not_a_replacement(self, tmp_path):
        from media_preview_generator.processing.preview_sources import _replacement_video

        root = self._tv_root(tmp_path)
        show = root / "Daily"
        _video(show / "Daily 2024-05-01-sample.mkv")
        missing = show / "Season 1" / "Daily 2024-05-01.mkv"
        missing.parent.mkdir(parents=True)

        assert _replacement_video(str(missing), movie_library=False, library_roots=[str(root)]) is None

    def test_another_show_s_dated_episode_in_the_series_folder_is_not_a_replacement(self, tmp_path):
        from media_preview_generator.processing.preview_sources import _replacement_video

        root = self._tv_root(tmp_path)
        show = root / "Anime"
        _video(show / "Other Daily 2024-05-01.mkv")
        missing = show / "Season 1" / "Daily 2024-05-01.mkv"
        missing.parent.mkdir(parents=True)

        assert _replacement_video(str(missing), movie_library=False, library_roots=[str(root)]) is None

    def test_the_same_show_s_dated_episode_in_the_series_folder_is_a_replacement(self, tmp_path):
        from media_preview_generator.processing.preview_sources import _replacement_video

        root = self._tv_root(tmp_path)
        show = root / "Daily"
        _video(show / "Daily - 2024-05-01.mkv")
        missing = show / "Season 1" / "Daily 2024.05.01.mkv"
        missing.parent.mkdir(parents=True)

        found = _replacement_video(str(missing), movie_library=False, library_roots=[str(root)])

        assert found == "Daily - 2024-05-01.mkv"

    def test_a_season_folder_that_is_a_symlink_is_not_searched(self, tmp_path):
        from media_preview_generator.processing.preview_sources import _episode_search_folders

        root = self._tv_root(tmp_path)
        show = root / "Show (2020)"
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        show.mkdir(parents=True)
        (show / "Season 01").symlink_to(elsewhere, target_is_directory=True)
        (show / "Season 02").mkdir()

        assert _episode_search_folders(str(show), [str(root)]) == [str(show), str(show / "Season 02")]

    def test_another_show_s_episode_in_the_series_folder_is_not_a_replacement(self, tmp_path):
        from media_preview_generator.processing.preview_sources import _replacement_video

        root = self._tv_root(tmp_path)
        anime = root / "Anime"
        _video(anime / "B S01E01.mkv")
        missing = anime / "Season 1" / "A S01E01.mkv"
        missing.parent.mkdir(parents=True)

        assert _replacement_video(str(missing), movie_library=False, library_roots=[str(root)]) is None

    def test_the_same_show_under_another_spelling_of_its_title_is_a_replacement(self, tmp_path):
        from media_preview_generator.processing.preview_sources import _replacement_video

        root = self._tv_root(tmp_path)
        show = root / "Show Name"
        _video(show / "Show.Name.S01E05.1080p.mkv")
        missing = show / "Season 1" / "Show Name - S01E05 - Old.mkv"
        missing.parent.mkdir(parents=True)

        assert _replacement_video(str(missing), movie_library=False, library_roots=[str(root)]) == (
            "Show.Name.S01E05.1080p.mkv"
        )

    def test_a_different_episode_is_not_a_replacement(self, tmp_path):
        from media_preview_generator.processing.preview_sources import _replacement_video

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

    def test_a_file_directly_in_a_library_folder_never_reads_as_replaced(self, mock_config, tmp_path):
        # A stale mount can show the library folder with only a leftover: nothing seen there proves a deletion.
        root = self._tv_root(tmp_path)
        _video(root / "Season 01" / "Show - S01E05 - New.mkv")
        missing = root / "Show - S01E05 - Old.mkv"

        self._assert_retries(self._run(missing, _emby_registry(root), mock_config), missing)

    def test_at_most_fifty_season_subfolders_are_searched(self, tmp_path):
        from media_preview_generator.processing.preview_sources import _MAX_SEASON_SUBFOLDERS, _episode_search_folders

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
    def test_replacement_on_another_disk_with_the_show_gone_from_this_one(self, mock_config, tmp_path, mapped):
        disk1, disk2 = self._disks(tmp_path)
        missing = disk1 / "TV Shows" / self.SHOW / "Season 01" / self.OLD
        _video(disk2 / "TV Shows" / self.SHOW / "Season 01" / self.NEW)

        result = self._run(missing, _spanning_registry([disk1, disk2], mapped=mapped), mock_config)

        self._assert_replaced(result, missing)

    def test_replacement_on_another_disk_with_other_episodes_still_on_this_one(self, mock_config, tmp_path):
        disk1, disk2 = self._disks(tmp_path)
        season = disk1 / "TV Shows" / self.SHOW / "Season 01"
        _video(season / "Brothers (2026) - S01E01 - On the Road.mkv")
        missing = season / self.OLD
        _video(disk2 / "TV Shows" / self.SHOW / "Season 01" / self.NEW)

        result = self._run(missing, _spanning_registry([disk1, disk2]), mock_config)

        self._assert_replaced(result, missing)

    def test_replacement_on_the_third_disk_past_one_without_the_show(self, mock_config, tmp_path):
        disk1, disk2, disk3 = self._disks(tmp_path, 3)
        missing = disk1 / "TV Shows" / self.SHOW / "Season 01" / self.OLD
        _video(disk3 / "TV Shows" / self.SHOW / "Season 01" / self.NEW)

        result = self._run(missing, _spanning_registry([disk1, disk2, disk3]), mock_config)

        self._assert_replaced(result, missing)

    def test_replacement_in_the_files_own_folder_is_named_before_one_on_another_disk(self, mock_config, tmp_path):
        disk1, disk2 = self._disks(tmp_path)
        season = disk1 / "TV Shows" / self.SHOW / "Season 01"
        _video(season / "Brothers (2026) - S01E03 - Little Woody-SAME-DISK.mkv")
        missing = season / self.OLD
        _video(disk2 / "TV Shows" / self.SHOW / "Season 01" / self.NEW)

        result = self._run(missing, _spanning_registry([disk1, disk2]), mock_config)

        self._assert_replaced(result, missing, "Brothers (2026) - S01E03 - Little Woody-SAME-DISK.mkv")

    @pytest.mark.parametrize("kind", ["movies", "movie"], ids=["emby-movies", "plex-movie"])
    def test_movie_replaced_by_the_one_feature_in_its_folder_on_another_disk(self, mock_config, tmp_path, kind):
        disks = [tmp_path / "disk1", tmp_path / "disk2"]
        for disk in disks:
            _video(disk / "Movies" / "Kept Movie (2001)" / "Kept Movie (2001).mkv")
        missing = disks[0] / "Movies" / "Film (2021)" / "Film (2021) - 1080p-GRP.mkv"
        _video(disks[1] / "Movies" / "Film (2021)" / "Film (2021) - 2160p.mkv")
        _video(disks[1] / "Movies" / "Film (2021)" / "Film (2021)-trailer.mkv")

        result = self._run(missing, _spanning_registry(disks, folder="Movies", kind=kind), mock_config)

        self._assert_replaced(result, missing, "Film (2021) - 2160p.mkv")

    def test_no_replacement_on_any_disk_still_retries(self, mock_config, tmp_path):
        disk1, disk2 = self._disks(tmp_path)
        missing = disk1 / "TV Shows" / self.SHOW / "Season 01" / self.OLD
        _video(disk2 / "TV Shows" / self.SHOW / "Season 01" / "Brothers (2026) - S01E01 - On the Road.mkv")
        _video(disk2 / "TV Shows" / self.SHOW / "Season 02" / "Brothers (2026) - S02E03 - Other Season.mkv")

        self._assert_retries(self._run(missing, _spanning_registry([disk1, disk2]), mock_config), missing)

    @pytest.mark.parametrize("state", ["missing", "empty", "empty-library-folder"])
    def test_other_disk_missing_or_empty_still_retries(self, mock_config, tmp_path, state):
        """A disk that isn't mounted (or shows a stale, empty underlay) holds nothing to see: not proof of anything."""
        disk1, disk2 = self._mounted(tmp_path / "disk1"), tmp_path / "disk2"
        if state == "empty":
            disk2.mkdir()
        elif state == "empty-library-folder":
            (disk2 / "TV Shows").mkdir(parents=True)
        missing = disk1 / "TV Shows" / self.SHOW / "Season 01" / self.OLD

        self._assert_retries(self._run(missing, _spanning_registry([disk1, disk2]), mock_config), missing)

    @pytest.mark.parametrize("state", ["missing", "empty"])
    def test_one_unmounted_disk_does_not_hide_a_replacement_on_another(self, mock_config, tmp_path, state):
        disk1, disk2, disk3 = self._mounted(tmp_path / "disk1"), tmp_path / "disk2", self._mounted(tmp_path / "disk3")
        if state == "empty":
            disk2.mkdir()
        missing = disk1 / "TV Shows" / self.SHOW / "Season 01" / self.OLD
        _video(disk3 / "TV Shows" / self.SHOW / "Season 01" / self.NEW)

        result = self._run(missing, _spanning_registry([disk1, disk2, disk3]), mock_config)

        self._assert_replaced(result, missing)

    @pytest.mark.parametrize("state", ["missing", "empty", "empty-library-folder"])
    def test_files_own_disk_unmounted_still_retries_whatever_another_disk_holds(self, mock_config, tmp_path, state):
        """The missing file may be sitting on its own disk, out of sight: a same-episode file elsewhere proves
        nothing."""
        disk1, disk2 = tmp_path / "disk1", self._mounted(tmp_path / "disk2")
        if state == "empty":
            disk1.mkdir()
        elif state == "empty-library-folder":
            (disk1 / "TV Shows").mkdir(parents=True)
        missing = disk1 / "TV Shows" / self.SHOW / "Season 01" / self.OLD
        _video(disk2 / "TV Shows" / self.SHOW / "Season 01" / self.NEW)

        self._assert_retries(self._run(missing, _spanning_registry([disk1, disk2]), mock_config), missing)

    def test_same_episode_in_another_library_on_another_disk_still_retries(self, mock_config, tmp_path):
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

        self._assert_retries(self._run(missing, ServerRegistry.from_settings([cfg]), mock_config), missing)

    def test_same_named_file_on_another_disk_is_not_a_replacement(self, tmp_path):
        """The file itself on another disk of its library has moved, not been replaced (Intro & Credits asks this
        without previews' sibling-mount rebind in front of it)."""
        from media_preview_generator.processing.preview_sources import source_replaced_reason

        disk1, disk2 = self._disks(tmp_path)
        missing = disk1 / "TV Shows" / self.SHOW / "Season 01" / self.OLD
        _video(disk2 / "TV Shows" / self.SHOW / "Season 01" / self.OLD)

        assert source_replaced_reason(str(missing), _spanning_registry([disk1, disk2])) is None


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

    def test_reuses_the_preview_of_a_server_that_owns_only_the_new_mount(self, mock_config, tmp_path):
        from media_preview_generator.output.journal import write_meta

        media_file = _seed_canonical_file(tmp_path / "live", name="Movie.mkv")
        emby_bif = media_file.parent / "Movie-320-10.bif"
        frame = io.BytesIO()
        Image.new("RGB", (320, 180), (10, 20, 30)).save(frame, "JPEG")
        write_bif(emby_bif, jpegs=[frame.getvalue()] * 3)
        write_meta([emby_bif], str(media_file), publisher="emby_sidecar")
        mock_config.thumbnail_interval = 10

        with patch("media_preview_generator.processing.preview_frames.generate_images") as generate:
            result = process_canonical_path(
                canonical_path=str(tmp_path / "stale" / "Movie.mkv"),
                registry=self._registry(tmp_path),
                config=mock_config,
                item_id_by_server={"jelly-1": "jf-item"},
            )

        assert generate.call_count == 0
        assert {p.server_id: p.frame_source for p in result.publishers} == {
            "emby-1": "output_existed",
            "jelly-1": "cache_hit",
        }

    def test_job_limited_to_a_server_without_the_new_mount_has_no_owner(self, mock_config, tmp_path):
        _seed_canonical_file(tmp_path / "live", name="Movie.mkv")

        with patch("media_preview_generator.processing.preview_frames.generate_images") as generate:
            result = process_canonical_path(
                canonical_path=str(tmp_path / "stale" / "Movie.mkv"),
                registry=self._registry(tmp_path, pin_only_stale=True),
                config=mock_config,
                server_id_filter="jelly-1",
            )

        assert generate.call_count == 0
        assert result.status is MultiServerStatus.NO_OWNERS
        assert result.message == "No Previews library of this job's servers (jelly-1) holds the file where it is now"

    @pytest.mark.parametrize("pin", ["jelly-1", frozenset({"jelly-1"})], ids=["one-server", "picked-set"])
    def test_job_limited_to_one_of_two_owners_publishes_to_it_alone(self, mock_config, tmp_path, pin):
        """Jellyfin holds both mounts and is the job's pin; Emby holds only the new one, lends its preview and is left
        alone."""
        from media_preview_generator.output.journal import write_meta

        media_file = _seed_canonical_file(tmp_path / "live", name="Movie.mkv")
        emby_bif = media_file.parent / "Movie-320-10.bif"
        frame = io.BytesIO()
        Image.new("RGB", (320, 180), (10, 20, 30)).save(frame, "JPEG")
        write_bif(emby_bif, jpegs=[frame.getvalue()] * 3)
        write_meta([emby_bif], str(media_file), publisher="emby_sidecar")
        mock_config.thumbnail_interval = 10

        with patch("media_preview_generator.processing.preview_frames.generate_images") as generate:
            result = process_canonical_path(
                canonical_path=str(tmp_path / "stale" / "Movie.mkv"),
                registry=self._registry(tmp_path),
                config=mock_config,
                item_id_by_server={"jelly-1": "jf-item"},
                server_id_filter=pin,
            )

        assert generate.call_count == 0
        assert {p.server_id: p.frame_source for p in result.publishers} == {"jelly-1": "cache_hit"}

    def test_a_new_mount_that_is_in_no_library_has_no_owner(self, mock_config, tmp_path):
        _seed_canonical_file(tmp_path / "live", name="Movie.mkv")
        cfg = _server_config(
            server_id="emby-1",
            server_type=ServerType.EMBY,
            libraries=[Library(id="1", name="Movies", remote_paths=(str(tmp_path / "stale"),), enabled=True)],
        )
        cfg["path_mappings"] = [
            {"plex_prefix": str(tmp_path / disk), "local_prefix": str(tmp_path / disk)} for disk in ("stale", "live")
        ]

        with patch("media_preview_generator.processing.preview_frames.generate_images") as generate:
            result = process_canonical_path(
                canonical_path=str(tmp_path / "stale" / "Movie.mkv"),
                registry=ServerRegistry.from_settings([cfg]),
                config=mock_config,
            )

        assert generate.call_count == 0
        assert result.status is MultiServerStatus.NO_OWNERS
        assert result.message == "No server has an enabled library holding the file where it is now"
