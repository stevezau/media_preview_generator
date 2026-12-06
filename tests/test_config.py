"""
Tests for config.py module.

Tests configuration loading, validation, path checking,
FFmpeg detection, and environment-specific behavior.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.config import (
    ConfigValidationError,
    derive_legacy_plex_view,
    expand_path_mapping_candidates,
    get_path_mapping_pairs,
    is_path_excluded,
    load_config,
    local_path_to_webhook_aliases,
    normalize_exclude_paths,
    normalize_path_mappings,
    path_to_canonical_local,
    plex_path_to_local,
    show_docker_help,
    split_library_selectors,
    thread_totals_from_ui_settings,
    validate_processing_thread_totals,
)


@pytest.fixture(autouse=True)
def _isolate_config(tmp_path, monkeypatch):
    """Ensure load_config uses a fresh empty settings.json and no .env file."""
    from media_preview_generator.web import settings_manager

    monkeypatch.setattr(settings_manager, "_settings_manager", None)
    monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr("media_preview_generator.config.load_dotenv", lambda: None)

    # Clear config cache to avoid stale values between tests
    from media_preview_generator.config import clear_config_cache

    clear_config_cache()


def _set_test_env(monkeypatch_or_patch_dict, args_ns):
    """Convert a SimpleNamespace of 'CLI args' to environment variables.

    Bridges old CLI-arg-based tests to the new settings.json/env-var model.
    """
    _field_to_env = {
        "plex_url": "PLEX_URL",
        "plex_token": "PLEX_TOKEN",
        "plex_config_folder": "PLEX_CONFIG_FOLDER",
        "plex_timeout": "PLEX_TIMEOUT",
        "plex_libraries": "PLEX_LIBRARIES",
        "plex_local_videos_path_mapping": "PLEX_LOCAL_VIDEOS_PATH_MAPPING",
        "plex_videos_path_mapping": "PLEX_VIDEOS_PATH_MAPPING",
        "plex_bif_frame_interval": "PLEX_BIF_FRAME_INTERVAL",
        "thumbnail_quality": "THUMBNAIL_QUALITY",
        "regenerate_thumbnails": "REGENERATE_THUMBNAILS",
        "gpu_threads": "GPU_THREADS",
        "cpu_threads": "CPU_THREADS",
        "ffmpeg_threads": "FFMPEG_THREADS",
        "tmp_folder": "TMP_FOLDER",
        "log_level": "LOG_LEVEL",
    }
    env = {}
    for field, env_key in _field_to_env.items():
        val = getattr(args_ns, field, None)
        if val is not None:
            if isinstance(val, bool):
                env[env_key] = "true" if val else "false"
            else:
                env[env_key] = str(val)
    return env


class TestGetPathMappingPairs:
    """Test path mapping pair parsing (single, mergefs, explicit pairs)."""

    def test_get_path_mapping_pairs_single(self):
        """Single Plex and single local returns one pair."""
        assert get_path_mapping_pairs("/data/media", "/media") == [("/data/media", "/media")]

    def test_get_path_mapping_pairs_mergefs(self):
        """Multiple Plex roots and one local returns all Plex mapped to that local."""
        assert get_path_mapping_pairs("/data_disk1;/data_disk2;/data_disk3", "/data") == [
            ("/data_disk1", "/data"),
            ("/data_disk2", "/data"),
            ("/data_disk3", "/data"),
        ]

    def test_get_path_mapping_pairs_same_count(self):
        """Same number of Plex and local pairs by index."""
        assert get_path_mapping_pairs("/a;/b", "/x;/y") == [
            ("/a", "/x"),
            ("/b", "/y"),
        ]

    def test_get_path_mapping_pairs_empty(self):
        """Empty or missing mapping returns empty list."""
        assert get_path_mapping_pairs("", "/media") == []
        assert get_path_mapping_pairs("/data", "") == []
        assert get_path_mapping_pairs("", "") == []
        assert get_path_mapping_pairs(None, "/media") == []
        assert get_path_mapping_pairs("/data", None) == []

    def test_get_path_mapping_pairs_strips_whitespace(self):
        """Semicolon-separated values are stripped."""
        assert get_path_mapping_pairs("  /a  ;  /b  ", "  /x  ") == [
            ("/a", "/x"),
            ("/b", "/x"),
        ]

    def test_get_path_mapping_pairs_mismatched_lengths_fallback(self):
        """Legacy: 3 plex vs 2 local uses first of each (backward compat)."""
        assert get_path_mapping_pairs("/a;/b;/c", "/x;/y") == [("/a", "/x")]


class TestSplitLibrarySelectors:
    """Test splitting selected library values into IDs and names."""

    def test_split_library_selectors_ids_only(self):
        """Numeric selectors are treated as Plex section IDs."""
        ids, names = split_library_selectors(["1", 2, "003"])
        assert ids == ["1", "2", "003"]
        assert names == []

    def test_split_library_selectors_names_only(self):
        """Non-numeric selectors are normalized as lowercase titles."""
        ids, names = split_library_selectors(["Movies", " TV Shows "])
        assert ids == []
        assert names == ["movies", "tv shows"]

    def test_split_library_selectors_mixed_and_deduplicated(self):
        """Mixed selectors are split and deduplicated while preserving order."""
        ids, names = split_library_selectors(["1", "Movies", "1", "movies", "2", "TV Shows", "", None])
        assert ids == ["1", "2"]
        assert names == ["movies", "tv shows"]

    def test_split_library_selectors_jellyfin_uuid_is_id(self):
        """Jellyfin library IDs are 32-char hex UUIDs and must be recognised as IDs.

        Regression: previously, ``_is_library_id_value`` accepted only digit
        strings (the Plex-section-ID convention). Jellyfin UUIDs like
        ``"f137a2dd21bbc1b99aa5c0f6bf02a805"`` were silently bucketed as
        library *titles*. The downstream multi-server scan path doesn't
        apply the title filter, so the user's library selection was
        discarded and MPG fell back to scanning ALL libraries on the
        server — a "successful" job that processed the wrong items.
        """
        # Hyphenated UUID
        ids, names = split_library_selectors(["f137a2dd-21bb-c1b9-9aa5-c0f6bf02a805"])
        assert ids == ["f137a2dd-21bb-c1b9-9aa5-c0f6bf02a805"]
        assert names == []

        # Bare hex (no dashes) — Jellyfin's actual /Library/MediaFolders shape
        ids, names = split_library_selectors(["f137a2dd21bbc1b99aa5c0f6bf02a805"])
        assert ids == ["f137a2dd21bbc1b99aa5c0f6bf02a805"]
        assert names == []

        # Mixed: Plex digit + Emby digit + JF UUID + a real title
        ids, names = split_library_selectors(["1", "3", "f137a2dd21bbc1b99aa5c0f6bf02a805", "Movies"])
        assert ids == ["1", "3", "f137a2dd21bbc1b99aa5c0f6bf02a805"]
        assert names == ["movies"]

    def test_split_library_selectors_non_uuid_non_digit_stays_title(self):
        """Strings that aren't digit-only AND aren't 32-char hex stay as titles."""
        ids, names = split_library_selectors(["completely-fake-id-12345", "TV Shows"])
        assert ids == []
        assert names == ["completely-fake-id-12345", "tv shows"]


class TestExpandPathMappingCandidates:
    """Test multi-row path candidate fan-out across mapping rows."""

    def test_expand_candidates_webhook_to_multiple_plex_roots(self):
        """Webhook path /data should fan out to all matching Plex/local roots."""
        path_mappings = [
            {
                "plex_prefix": "/data_16tb",
                "local_prefix": "/data_16tb",
                "webhook_prefixes": ["/data"],
            },
            {
                "plex_prefix": "/data_16tb2",
                "local_prefix": "/data_16tb2",
                "webhook_prefixes": ["/data"],
            },
        ]
        candidates = expand_path_mapping_candidates("/data/tv/Show/S01E01.mkv", path_mappings)
        assert "/data/tv/Show/S01E01.mkv" in candidates
        assert "/data_16tb/tv/Show/S01E01.mkv" in candidates
        assert "/data_16tb2/tv/Show/S01E01.mkv" in candidates

    def test_expand_candidates_local_to_multiple_plex_roots_without_webhook_aliases(
        self,
    ):
        """Legacy-style rows still fan out from local prefix to each Plex root."""
        path_mappings = [
            {
                "plex_prefix": "/data_16tb1",
                "local_prefix": "/data",
                "webhook_prefixes": [],
            },
            {
                "plex_prefix": "/data_16tb2",
                "local_prefix": "/data",
                "webhook_prefixes": [],
            },
        ]
        candidates = expand_path_mapping_candidates("/data/tv/Show/S01E03.mkv", path_mappings)
        assert "/data/tv/Show/S01E03.mkv" in candidates
        assert "/data_16tb1/tv/Show/S01E03.mkv" in candidates
        assert "/data_16tb2/tv/Show/S01E03.mkv" in candidates

    def test_expand_candidates_windows_backslash_path(self):
        """Windows backslash paths are normalized and matched correctly."""
        path_mappings = [
            {
                "plex_prefix": "F:/Videos/TV Shows",
                "local_prefix": "/data/tv",
                "webhook_prefixes": [],
            },
        ]
        candidates = expand_path_mapping_candidates("F:\\Videos\\TV Shows\\Show\\S01E01.mkv", path_mappings)
        assert "F:/Videos/TV Shows/Show/S01E01.mkv" in candidates
        assert "/data/tv/Show/S01E01.mkv" in candidates

    @pytest.mark.parametrize("prefix", ["D:\\Media", "D:/Media"])
    def test_expand_candidates_include_a_windows_servers_own_backslashed_path(self, prefix):
        """Plex on Windows stores ``D:\\Media\\TV\\...``; the chapter lookup asks for that exact path."""
        candidates = expand_path_mapping_candidates(
            "/data/TV/Show/S01E01.mkv", [{"plex_prefix": prefix, "local_prefix": "/data"}]
        )
        assert r"D:\Media\TV\Show\S01E01.mkv" in candidates
        assert "D:/Media/TV/Show/S01E01.mkv" in candidates

    def test_expand_candidates_never_add_backslashes_for_linux_servers(self):
        candidates = expand_path_mapping_candidates(
            "/data/TV/Show/S01E01.mkv", [{"plex_prefix": "/media", "local_prefix": "/data"}]
        )
        assert candidates == ["/data/TV/Show/S01E01.mkv", "/media/TV/Show/S01E01.mkv"]

    @pytest.mark.parametrize(
        "row",
        [
            pytest.param({"remote_prefix": "/mnt", "local_prefix": "/data"}, id="remote_prefix_only"),
            pytest.param({"plex_prefix": "/mnt", "local_prefix": "/data"}, id="plex_prefix_only"),
            pytest.param(
                {"remote_prefix": "/mnt", "plex_prefix": "/stale", "local_prefix": "/data"},
                id="both_remote_wins",
            ),
        ],
    )
    def test_expand_candidates_reads_remote_prefix_or_legacy_plex_prefix(self, row):
        """The server-side prefix key can be ``remote_prefix`` (documented) or legacy ``plex_prefix``.

        Per-server rows reach this helper raw from settings.json, so a
        ``remote_prefix``-only row used to produce no mapped candidate and
        item lookups silently missed.
        """
        assert expand_path_mapping_candidates("/data/x.mkv", [row]) == ["/data/x.mkv", "/mnt/x.mkv"]
        assert expand_path_mapping_candidates("/mnt/x.mkv", [row]) == ["/mnt/x.mkv", "/data/x.mkv"]

    @pytest.mark.parametrize(
        "row",
        [
            pytest.param(
                {"remote_prefix": "/mnt", "local_prefix": "/data", "webhook_prefixes": ["/hook"]},
                id="remote_prefix_only",
            ),
            pytest.param(
                {"plex_prefix": "/mnt", "local_prefix": "/data", "webhook_prefixes": ["/hook"]},
                id="plex_prefix_only",
            ),
            pytest.param(
                {
                    "remote_prefix": "/mnt",
                    "plex_prefix": "/stale",
                    "local_prefix": "/data",
                    "webhook_prefixes": ["/hook"],
                },
                id="both_remote_wins",
            ),
        ],
    )
    def test_expand_candidates_webhook_alias_fans_out_to_remote_prefix(self, row):
        """A webhook alias expands to the local form and the server-side form from either key."""
        assert expand_path_mapping_candidates("/hook/x.mkv", [row]) == ["/hook/x.mkv", "/data/x.mkv", "/mnt/x.mkv"]


class TestNormalizePathMappings:
    """Test path_mappings normalization from settings (new format and legacy)."""

    def test_normalize_path_mappings_new_format(self):
        """New path_mappings list is validated and returned."""
        settings = {
            "path_mappings": [
                {
                    "plex_prefix": "/data",
                    "local_prefix": "/mnt/data",
                    "webhook_prefixes": [],
                },
                {
                    "plex_prefix": "/data_disk1",
                    "local_prefix": "/data",
                    "webhook_prefixes": ["/data"],
                },
            ]
        }
        result = normalize_path_mappings(settings)
        assert len(result) == 2
        assert result[0]["plex_prefix"] == "/data"
        assert result[0]["local_prefix"] == "/mnt/data"
        assert result[0]["webhook_prefixes"] == []
        assert result[1]["webhook_prefixes"] == ["/data"]

    def test_normalize_path_mappings_legacy(self):
        """Legacy semicolon pair is converted to path_mappings."""
        settings = {
            "plex_videos_path_mapping": "/data_disk1;/data_disk2",
            "plex_local_videos_path_mapping": "/data",
        }
        result = normalize_path_mappings(settings)
        assert len(result) == 2
        assert result[0] == {
            "plex_prefix": "/data_disk1",
            "local_prefix": "/data",
            "webhook_prefixes": [],
        }
        assert result[1] == {
            "plex_prefix": "/data_disk2",
            "local_prefix": "/data",
            "webhook_prefixes": [],
        }

    def test_normalize_path_mappings_empty(self):
        """Empty or missing settings returns empty list."""
        assert normalize_path_mappings({}) == []
        assert normalize_path_mappings({"path_mappings": []}) == []
        assert normalize_path_mappings({"plex_videos_path_mapping": ""}) == []

    def test_normalize_path_mappings_new_format_precedence_over_legacy(self):
        """When both path_mappings and legacy pair exist, new format wins."""
        settings = {
            "path_mappings": [
                {
                    "plex_prefix": "/plex",
                    "local_prefix": "/local",
                    "webhook_prefixes": [],
                },
            ],
            "plex_videos_path_mapping": "/legacy_plex",
            "plex_local_videos_path_mapping": "/legacy_local",
        }
        result = normalize_path_mappings(settings)
        assert len(result) == 1
        assert result[0]["plex_prefix"] == "/plex"
        assert result[0]["local_prefix"] == "/local"

    def test_normalize_path_mappings_accepts_modern_remote_prefix_key(self):
        """Per-server schema uses ``remote_prefix``; the resolver must accept it.

        ``derive_legacy_plex_view`` passes the per-server entry's
        path_mappings through verbatim. Without this fallback they'd
        be silently dropped on entry to the legacy resolver, leaving
        a Plex job with no path translation at runtime.
        """
        settings = {
            "path_mappings": [
                {"remote_prefix": "/em-media", "local_prefix": "/data/media"},
                {"plex_prefix": "/plex-media", "local_prefix": "/data/plex"},  # legacy still works
            ],
        }
        result = normalize_path_mappings(settings)
        assert len(result) == 2
        # Both rows normalize to the legacy plex_prefix output shape.
        assert result[0]["plex_prefix"] == "/em-media"
        assert result[0]["local_prefix"] == "/data/media"
        assert result[1]["plex_prefix"] == "/plex-media"
        assert result[1]["local_prefix"] == "/data/plex"

    def test_normalize_path_mappings_skips_malformed_rows(self):
        """Non-dict entries and rows missing plex/local are skipped."""
        settings = {
            "path_mappings": [
                {"plex_prefix": "/a", "local_prefix": "/x", "webhook_prefixes": []},
                "not a dict",
                {"plex_prefix": "/b", "local_prefix": ""},  # missing local
                {"plex_prefix": "", "local_prefix": "/y"},  # missing plex
                {"local_prefix": "/z"},  # missing plex_prefix
                {
                    "plex_prefix": "/c",
                    "local_prefix": "/w",
                    "webhook_prefixes": ["/data"],
                },
            ]
        }
        result = normalize_path_mappings(settings)
        assert len(result) == 2
        assert result[0]["plex_prefix"] == "/a"
        assert result[0]["local_prefix"] == "/x"
        assert result[1]["plex_prefix"] == "/c"
        assert result[1]["local_prefix"] == "/w"
        assert result[1]["webhook_prefixes"] == ["/data"]

    def test_normalize_path_mappings_empty_vs_missing_webhook_prefixes(self):
        """Empty list and missing webhook_prefixes key both yield webhook_prefixes=[]."""
        for settings in [
            {"path_mappings": [{"plex_prefix": "/p", "local_prefix": "/l"}]},
            {"path_mappings": [{"plex_prefix": "/p", "local_prefix": "/l", "webhook_prefixes": []}]},
        ]:
            result = normalize_path_mappings(settings)
            assert len(result) == 1
            assert result[0]["webhook_prefixes"] == []


class TestNormalizeExcludePaths:
    """Test exclude_paths normalization from settings."""

    def test_normalize_exclude_paths_list_of_dicts(self):
        """List of {value, type} is normalized."""
        raw = [
            {"value": "/mnt/media/archive", "type": "path"},
            {"value": r".*\.iso$", "type": "regex"},
        ]
        result = normalize_exclude_paths(raw)
        assert len(result) == 2
        assert result[0] == {"value": "/mnt/media/archive", "type": "path"}
        assert result[1] == {"value": r".*\.iso$", "type": "regex"}

    def test_normalize_exclude_paths_list_of_strings(self):
        """List of strings is treated as path prefix entries."""
        raw = ["/mnt/foo", "/mnt/bar"]
        result = normalize_exclude_paths(raw)
        assert len(result) == 2
        assert result[0] == {"value": "/mnt/foo", "type": "path"}
        assert result[1] == {"value": "/mnt/bar", "type": "path"}

    def test_normalize_exclude_paths_empty(self):
        """Empty or missing returns empty list."""
        assert normalize_exclude_paths(None) == []
        assert normalize_exclude_paths([]) == []
        assert normalize_exclude_paths({}) == []

    def test_normalize_exclude_paths_skips_empty_value(self):
        """Entries with empty value are skipped."""
        raw = [{"value": "", "type": "path"}, {"value": "  ", "type": "regex"}]
        assert normalize_exclude_paths(raw) == []

    def test_normalize_exclude_paths_invalid_type_defaults_to_path(self):
        """Invalid type is normalized to path."""
        raw = [{"value": "/x", "type": "other"}]
        result = normalize_exclude_paths(raw)
        assert result[0]["type"] == "path"


class TestIsPathExcluded:
    """Test is_path_excluded (path prefix and regex)."""

    def test_is_path_excluded_empty(self):
        """No exclude list or empty path returns False."""
        assert is_path_excluded("", []) is False
        assert is_path_excluded("/mnt/foo", None) is False
        assert is_path_excluded("/mnt/foo", []) is False

    def test_is_path_excluded_path_prefix_match(self):
        """Path prefix excludes subpaths."""
        exclude = [{"value": "/mnt/media/archive", "type": "path"}]
        assert is_path_excluded("/mnt/media/archive", exclude) is True
        assert is_path_excluded("/mnt/media/archive/video.mkv", exclude) is True
        assert is_path_excluded("/mnt/media/archive/sub/movie.mkv", exclude) is True
        assert is_path_excluded("/mnt/media/other/video.mkv", exclude) is False
        assert is_path_excluded("/mnt/media/archived/video.mkv", exclude) is False

    def test_is_path_excluded_path_prefix_normalized(self):
        """Trailing slashes are handled for prefix match."""
        exclude = [{"value": "/mnt/media/foo/", "type": "path"}]
        assert is_path_excluded("/mnt/media/foo/video.mkv", exclude) is True
        assert is_path_excluded("/mnt/media/foo", exclude) is True

    def test_is_path_excluded_regex_match(self):
        """Regex type matches full path."""
        exclude = [{"value": r".*\.iso$", "type": "regex"}]
        assert is_path_excluded("/mnt/media/disc.iso", exclude) is True
        assert is_path_excluded("/any/path/file.iso", exclude) is True
        assert is_path_excluded("/mnt/media/disc.iso.bak", exclude) is False
        assert is_path_excluded("/mnt/media/video.mkv", exclude) is False

    def test_is_path_excluded_regex_invalid_skipped(self):
        """Invalid regex does not match and does not raise."""
        exclude = [{"value": "[invalid(regex", "type": "regex"}]
        assert is_path_excluded("/mnt/foo", exclude) is False

    def test_is_path_excluded_first_match_wins(self):
        """First matching rule excludes."""
        exclude = [
            {"value": "/mnt/media/archive", "type": "path"},
            {"value": r".*\.mkv$", "type": "regex"},
        ]
        assert is_path_excluded("/mnt/media/archive/video.mkv", exclude) is True
        assert is_path_excluded("/mnt/other/video.mkv", exclude) is True


class TestPathToCanonicalLocal:
    """Test path_to_canonical_local and plex_path_to_local."""

    def test_plex_to_local_single(self):
        """Plex path is mapped to local."""
        mappings = [
            {
                "plex_prefix": "/data",
                "local_prefix": "/mnt/data",
                "webhook_prefixes": [],
            }
        ]
        assert path_to_canonical_local("/data/Movies/foo.mkv", mappings) == "/mnt/data/Movies/foo.mkv"
        assert plex_path_to_local("/data/Movies/foo.mkv", mappings) == "/mnt/data/Movies/foo.mkv"

    def test_webhook_to_local(self):
        """Webhook path (webhook_prefixes) maps to same local as plex."""
        mappings = [
            {
                "plex_prefix": "/data_disk1",
                "local_prefix": "/data",
                "webhook_prefixes": ["/data"],
            }
        ]
        assert path_to_canonical_local("/data/Movies/foo.mkv", mappings) == "/data/Movies/foo.mkv"
        assert path_to_canonical_local("/data_disk1/Movies/foo.mkv", mappings) == "/data/Movies/foo.mkv"

    def test_no_partial_match(self):
        """Prefix /data does not match /database."""
        mappings = [
            {
                "plex_prefix": "/data",
                "local_prefix": "/mnt/data",
                "webhook_prefixes": [],
            }
        ]
        assert path_to_canonical_local("/database/x.mkv", mappings) == "/database/x.mkv"

    def test_empty_mappings_returns_unchanged(self):
        """Empty mappings returns path unchanged."""
        assert path_to_canonical_local("/data/foo.mkv", []) == "/data/foo.mkv"

    def test_mergerfs_multiple_plex_roots(self):
        """Multiple Plex roots map to one local (mergerfs)."""
        mappings = [
            {
                "plex_prefix": "/data_disk1",
                "local_prefix": "/data",
                "webhook_prefixes": [],
            },
            {
                "plex_prefix": "/data_disk2",
                "local_prefix": "/data",
                "webhook_prefixes": [],
            },
        ]
        assert path_to_canonical_local("/data_disk1/Movies/a.mkv", mappings) == "/data/Movies/a.mkv"
        assert path_to_canonical_local("/data_disk2/TV/b.mkv", mappings) == "/data/TV/b.mkv"

    def test_first_match_wins_overlapping_prefixes(self):
        """When multiple mappings could match, first matching row is used."""
        # /data is before /data_disk1; path /data_disk1/... matches second row only
        mappings = [
            {
                "plex_prefix": "/data",
                "local_prefix": "/mnt/data",
                "webhook_prefixes": [],
            },
            {
                "plex_prefix": "/data_disk1",
                "local_prefix": "/data",
                "webhook_prefixes": [],
            },
        ]
        assert path_to_canonical_local("/data/Movies/foo.mkv", mappings) == "/mnt/data/Movies/foo.mkv"
        assert path_to_canonical_local("/data_disk1/Movies/foo.mkv", mappings) == "/data/Movies/foo.mkv"

    def test_case_sensitive_prefix_match(self):
        """Prefix matching is case-sensitive; /Data does not match plex_prefix /data."""
        mappings = [
            {
                "plex_prefix": "/data",
                "local_prefix": "/mnt/data",
                "webhook_prefixes": [],
            }
        ]
        assert path_to_canonical_local("/data/Movies/foo.mkv", mappings) == "/mnt/data/Movies/foo.mkv"
        assert path_to_canonical_local("/Data/Movies/foo.mkv", mappings) == "/Data/Movies/foo.mkv"

    def test_first_match_plex_before_webhook_prefix(self):
        """When path matches both plex_prefix of row1 and webhook_prefix of row2, first row wins (plex)."""
        # Row1: plex /data -> /mnt/data; Row2: plex /other, local /other, webhook /data
        # Path /data/foo.mkv matches row1 by plex_prefix -> /mnt/data/foo.mkv
        mappings = [
            {
                "plex_prefix": "/data",
                "local_prefix": "/mnt/data",
                "webhook_prefixes": [],
            },
            {
                "plex_prefix": "/other",
                "local_prefix": "/other",
                "webhook_prefixes": ["/data"],
            },
        ]
        assert path_to_canonical_local("/data/foo.mkv", mappings) == "/mnt/data/foo.mkv"

    def test_windows_backslash_path_mapped_to_local(self):
        """Windows path with backslashes maps correctly to local path."""
        mappings = [
            {
                "plex_prefix": "F:/Videos/TV Shows",
                "local_prefix": "/data/tv",
                "webhook_prefixes": [],
            }
        ]
        assert path_to_canonical_local("F:\\Videos\\TV Shows\\Show\\S01E01.mkv", mappings) == "/data/tv/Show/S01E01.mkv"

    def test_windows_backslash_prefix_in_mapping(self):
        """Backslashes in mapping prefix config are also normalized."""
        mappings = [
            {
                "plex_prefix": "F:\\Videos\\TV Shows",
                "local_prefix": "/data/tv",
                "webhook_prefixes": [],
            }
        ]
        assert path_to_canonical_local("F:\\Videos\\TV Shows\\Show\\S01E01.mkv", mappings) == "/data/tv/Show/S01E01.mkv"

    def test_windows_webhook_prefix_maps_to_local(self):
        """Windows webhook prefix with backslashes resolves to local."""
        mappings = [
            {
                "plex_prefix": "F:/Videos/Movies",
                "local_prefix": "/data/movies",
                "webhook_prefixes": ["F:\\Videos\\Movies"],
            }
        ]
        assert path_to_canonical_local("F:\\Videos\\Movies\\film.mkv", mappings) == "/data/movies/film.mkv"

    @pytest.mark.parametrize(
        "row",
        [
            pytest.param({"remote_prefix": "/mnt", "local_prefix": "/data"}, id="remote_prefix_only"),
            pytest.param({"plex_prefix": "/mnt", "local_prefix": "/data"}, id="plex_prefix_only"),
            pytest.param(
                {"remote_prefix": "/mnt", "plex_prefix": "/stale", "local_prefix": "/data"},
                id="both_remote_wins",
            ),
        ],
    )
    def test_server_path_maps_to_local_when_row_uses_either_prefix_key(self, row):
        """PlexServer hands raw per-server rows to this helper, so it must read ``remote_prefix`` too."""
        assert path_to_canonical_local("/mnt/Movies/foo.mkv", [row]) == "/data/Movies/foo.mkv"
        # No cell maps /stale: the "both" row's legacy value is shadowed by remote_prefix.
        assert path_to_canonical_local("/stale/Movies/foo.mkv", [row]) == "/stale/Movies/foo.mkv"


class TestLocalPathToWebhookAliases:
    """Test local_path_to_webhook_aliases (for webhook matching when Plex and app see same disks)."""

    def test_returns_webhook_form_for_matching_row(self):
        """Local path under a row with webhook_prefixes returns that alias."""
        mappings = [
            {
                "plex_prefix": "/data_16tb1",
                "local_prefix": "/data_16tb1",
                "webhook_prefixes": ["/data"],
            }
        ]
        assert local_path_to_webhook_aliases("/data_16tb1/Movies/foo.mkv", mappings) == ["/data/Movies/foo.mkv"]

    def test_returns_empty_when_no_webhook_prefix(self):
        """Row without webhook_prefixes adds no alias."""
        mappings = [
            {
                "plex_prefix": "/data",
                "local_prefix": "/mnt/data",
                "webhook_prefixes": [],
            }
        ]
        assert local_path_to_webhook_aliases("/mnt/data/Movies/foo.mkv", mappings) == []

    def test_returns_empty_for_empty_mappings(self):
        assert local_path_to_webhook_aliases("/data/foo.mkv", []) == []

    def test_multiple_webhook_prefixes_returns_multiple_aliases(self):
        """Row with multiple webhook_prefixes returns one alias per prefix."""
        mappings = [
            {
                "plex_prefix": "/data_16tb1",
                "local_prefix": "/data_16tb1",
                "webhook_prefixes": ["/data", "/merged"],
            }
        ]
        result = local_path_to_webhook_aliases("/data_16tb1/Movies/foo.mkv", mappings)
        assert set(result) == {"/data/Movies/foo.mkv", "/merged/Movies/foo.mkv"}

    def test_skips_webhook_prefix_same_as_local_prefix(self):
        """When webhook_prefix equals local_prefix, that alias is skipped (no self-alias)."""
        mappings = [
            {
                "plex_prefix": "/data",
                "local_prefix": "/data",
                "webhook_prefixes": ["/data"],
            }
        ]
        # Implementation skips wp == local_prefix
        result = local_path_to_webhook_aliases("/data/Movies/foo.mkv", mappings)
        assert result == []


class TestDeriveLegacyPlexView:
    """Test the helper that flattens media_servers[0] into legacy plex_* keys.

    Every legacy reader (load_config, job_runner, recent_added_scanner,
    webhooks) keeps working when settings.json only has media_servers[0].
    """

    def test_empty_list_returns_empty(self):
        assert derive_legacy_plex_view([]) == {}

    def test_non_list_returns_empty(self):
        assert derive_legacy_plex_view(None) == {}
        assert derive_legacy_plex_view("not-a-list") == {}

    def test_no_plex_entry_returns_empty(self):
        # Only Emby/Jellyfin configured — derived view stays empty so the
        # legacy global plex_* keys remain authoritative for any consumer
        # that still wants Plex-flavoured config (none should, eventually).
        servers = [
            {"id": "1", "type": "emby", "name": "Emby", "url": "http://emby:8096", "enabled": True},
            {"id": "2", "type": "jellyfin", "name": "JF", "url": "http://jf:8096", "enabled": True},
        ]
        assert derive_legacy_plex_view(servers) == {}

    def test_disabled_plex_entry_is_skipped(self):
        servers = [
            {"id": "1", "type": "plex", "name": "Plex", "url": "http://plex:32400", "enabled": False},
        ]
        assert derive_legacy_plex_view(servers) == {}

    def test_first_enabled_plex_wins_over_later_entries(self):
        servers = [
            {
                "id": "1",
                "type": "plex",
                "name": "Plex A",
                "url": "http://a:32400",
                "enabled": True,
                "auth": {"token": "tok-a"},
            },
            {
                "id": "2",
                "type": "plex",
                "name": "Plex B",
                "url": "http://b:32400",
                "enabled": True,
                "auth": {"token": "tok-b"},
            },
        ]
        view = derive_legacy_plex_view(servers)
        assert view["plex_url"] == "http://a:32400"
        assert view["plex_token"] == "tok-a"

    def test_full_projection_round_trip(self):
        servers = [
            {
                "id": "plex-default",
                "type": "plex",
                "name": "Plex",
                "enabled": True,
                "url": "http://plex.lan:32400",
                "auth": {"method": "token", "token": "abc123"},
                "verify_ssl": False,
                "timeout": 90,
                "libraries": [
                    {"id": "1", "name": "Movies", "enabled": True},
                    {"id": "2", "name": "Anime", "enabled": False},
                    {"id": "3", "name": "TV", "enabled": True},
                ],
                "path_mappings": [{"plex_prefix": "/data", "local_prefix": "/mnt"}],
                "exclude_paths": [{"value": "/data/Trailers/", "type": "path"}],
                "output": {"adapter": "plex_bundle", "plex_config_folder": "/srv/plex_config", "frame_interval": 5},
            }
        ]
        view = derive_legacy_plex_view(servers)
        assert view == {
            "plex_url": "http://plex.lan:32400",
            "plex_token": "abc123",
            "plex_verify_ssl": False,
            "plex_timeout": 90,
            "plex_config_folder": "/srv/plex_config",
            "selected_libraries": ["1", "3"],  # disabled "Anime" excluded
            "path_mappings": [{"plex_prefix": "/data", "local_prefix": "/mnt"}],
            "exclude_paths": [{"value": "/data/Trailers/", "type": "path"}],
            # K2: server display name flows through to the Config so log
            # emitters can prefix lines with [<name>].
            "server_display_name": "Plex",
        }

    def test_empty_optional_fields_omitted(self):
        # No libraries / path_mappings / exclude_paths → the corresponding
        # keys are simply absent from the view, so callers fall back to
        # their normal default-handling rather than getting a forced empty list.
        servers = [
            {
                "id": "plex-default",
                "type": "plex",
                "url": "http://plex:32400",
                "enabled": True,
                "auth": {"token": "t"},
                "libraries": [],
                "path_mappings": [],
                "exclude_paths": [],
                "output": {},
            }
        ]
        view = derive_legacy_plex_view(servers)
        assert "selected_libraries" not in view
        assert "path_mappings" not in view
        assert "exclude_paths" not in view
        assert "plex_config_folder" not in view
        assert view["plex_url"] == "http://plex:32400"
        assert view["plex_token"] == "t"

    def test_server_id_pin_picks_specific_plex_in_multi_plex_install(self):
        """When the caller passes server_id='plex-b', derive from THAT entry,
        not the first enabled Plex. Used by job_runner so a job pinned to
        a specific Plex server gets that server's URL/token/path mappings."""
        servers = [
            {
                "id": "plex-a",
                "type": "plex",
                "name": "Plex A",
                "url": "http://a:32400",
                "enabled": True,
                "auth": {"token": "tok-a"},
                "path_mappings": [{"plex_prefix": "/a", "local_prefix": "/mnt/a"}],
            },
            {
                "id": "plex-b",
                "type": "plex",
                "name": "Plex B",
                "url": "http://b:32400",
                "enabled": True,
                "auth": {"token": "tok-b"},
                "path_mappings": [{"plex_prefix": "/b", "local_prefix": "/mnt/b"}],
            },
        ]
        view = derive_legacy_plex_view(servers, server_id="plex-b")
        assert view["plex_url"] == "http://b:32400"
        assert view["plex_token"] == "tok-b"
        assert view["path_mappings"] == [{"plex_prefix": "/b", "local_prefix": "/mnt/b"}]

    def test_server_id_pin_unknown_falls_back_to_first_plex(self):
        """Unknown server_id must not raise — fall back to the first-enabled
        Plex (the historical default) so callers keep working."""
        servers = [
            {"id": "plex-a", "type": "plex", "url": "http://a", "enabled": True, "auth": {"token": "a"}},
        ]
        view = derive_legacy_plex_view(servers, server_id="does-not-exist")
        assert view["plex_url"] == "http://a"

    def test_invalid_timeout_is_skipped(self):
        # Garbage timeout shouldn't blow up callers — we just omit the key
        # so the legacy default kicks in.
        servers = [
            {
                "id": "plex-default",
                "type": "plex",
                "url": "http://plex:32400",
                "enabled": True,
                "timeout": "not-a-number",
            }
        ]
        view = derive_legacy_plex_view(servers)
        assert "plex_timeout" not in view

    def test_server_display_name_uses_name_then_falls_back_to_id(self):
        """K2: server_display_name flows through. Prefers `name`, then `id`."""
        with_name = derive_legacy_plex_view(
            [
                {
                    "id": "plex-a",
                    "type": "plex",
                    "name": "Living Room",
                    "url": "http://a",
                    "enabled": True,
                    "auth": {"token": "x"},
                }
            ]
        )
        assert with_name["server_display_name"] == "Living Room"

        no_name = derive_legacy_plex_view(
            [{"id": "plex-only", "type": "plex", "url": "http://a", "enabled": True, "auth": {"token": "x"}}]
        )
        assert no_name["server_display_name"] == "plex-only"

    def test_pinned_server_picks_its_own_path_mappings_in_multi_plex(self):
        """K3: when a job is pinned to plex-b, the derived view must carry
        plex-b's path_mappings + exclude_paths, not plex-a's. Today's bug:
        derive_legacy_plex_view called without server_id falls back to the
        first Plex (plex-a), so a schedule pinned to plex-b silently runs
        against plex-a's mappings.
        """
        servers = [
            {
                "id": "plex-a",
                "type": "plex",
                "name": "Plex A",
                "url": "http://a",
                "enabled": True,
                "auth": {"token": "tok-a"},
                "path_mappings": [{"plex_prefix": "/a/data", "local_prefix": "/mnt/a"}],
                "exclude_paths": [{"value": "/a/Trailers", "type": "path"}],
            },
            {
                "id": "plex-b",
                "type": "plex",
                "name": "Plex B",
                "url": "http://b",
                "enabled": True,
                "auth": {"token": "tok-b"},
                "path_mappings": [{"plex_prefix": "/b/data", "local_prefix": "/mnt/b"}],
                "exclude_paths": [{"value": "/b/Trailers", "type": "path"}],
            },
        ]
        view_pinned_b = derive_legacy_plex_view(servers, server_id="plex-b")
        assert view_pinned_b["plex_url"] == "http://b"
        assert view_pinned_b["path_mappings"] == [{"plex_prefix": "/b/data", "local_prefix": "/mnt/b"}]
        assert view_pinned_b["exclude_paths"] == [{"value": "/b/Trailers", "type": "path"}]
        assert view_pinned_b["server_display_name"] == "Plex B"

        # Without pinning, falls back to the first enabled (plex-a's mappings).
        view_unpinned = derive_legacy_plex_view(servers)
        assert view_unpinned["path_mappings"] == [{"plex_prefix": "/a/data", "local_prefix": "/mnt/a"}]


class TestLoadConfig:
    """Test configuration loading and validation."""

    @patch("shutil.which")
    @patch("subprocess.run")
    @patch("os.path.exists")
    @patch("os.path.isdir")
    @patch("os.listdir")
    @patch("os.access")
    @patch("os.statvfs", create=True)
    @patch("media_preview_generator.logging_config.setup_logging")
    def test_load_config_all_required_present(
        self,
        mock_logging,
        mock_statvfs,
        mock_access,
        mock_listdir,
        mock_isdir,
        mock_exists,
        mock_run,
        mock_which,
    ):
        """Test that valid config loads successfully."""
        # Mock FFmpeg
        mock_which.return_value = "/usr/bin/ffmpeg"
        mock_run.return_value = MagicMock(returncode=0, stdout="ffmpeg version 7.0.0")

        # Mock file system - need to handle nested directory checks
        def mock_exists_fn(path):
            return True

        def mock_listdir_fn(path):
            # Check the specific path to determine what to return
            if "tmp" in path or path.startswith("/tmp"):
                # Tmp folder should be empty or not exist
                return []
            elif path.endswith("/localhost") or "/localhost" in path and not path.endswith("Media"):
                # Inside localhost directory - return hex folders
                return [
                    "0",
                    "1",
                    "2",
                    "3",
                    "4",
                    "5",
                    "6",
                    "7",
                    "8",
                    "9",
                    "a",
                    "b",
                    "c",
                    "d",
                    "e",
                    "f",
                ]
            elif path.endswith("/Media"):
                # Inside Media directory - return localhost
                return ["localhost"]
            else:
                # Top-level Plex directory - return standard folders
                return ["Cache", "Media", "Metadata", "Plug-ins", "Logs"]

        mock_exists.side_effect = mock_exists_fn
        mock_isdir.return_value = True
        mock_listdir.side_effect = mock_listdir_fn
        mock_access.return_value = True

        # Mock disk space
        statvfs_result = MagicMock()
        statvfs_result.f_frsize = 4096
        statvfs_result.f_bavail = 1024 * 1024 * 250  # 1GB+ free
        mock_statvfs.return_value = statvfs_result

        args = SimpleNamespace(
            plex_url="http://localhost:32400",
            plex_token="test_token",
            plex_config_folder="/config/plex/Library/Application Support/Plex Media Server",
            plex_timeout=60,
            plex_libraries=None,
            plex_local_videos_path_mapping=None,
            plex_videos_path_mapping=None,
            plex_bif_frame_interval=None,
            thumbnail_quality=None,
            regenerate_thumbnails=False,
            gpu_threads=None,
            cpu_threads=None,
            gpu_config=None,
            tmp_folder="/tmp/media_preview_generator",
            log_level=None,
        )

        env = _set_test_env(None, args)
        with patch.dict("os.environ", env, clear=False):
            config = load_config()

        assert config is not None
        assert config.plex_url == "http://localhost:32400"
        assert config.plex_token == "test_token"
        assert config.plex_verify_ssl is True

    # Workers on a node aren't in gpu_threads / cpu_threads (this app's own pool) but run jobs: no warning then.
    @pytest.mark.parametrize(
        ("worker_groups", "warned"),
        [
            (None, True),
            (
                [{"id": "n", "name": "Nodes", "enabled": True, "availability": {"mode": "always", "windows": []},
                  "members": [{"id": "c", "resource": "cpu", "device": None, "count": 1,
                               "job_types": ["previews"], "node": "lab-cpu"}]}],
                False,
            ),
        ],
        ids=["no-workers-anywhere", "workers-only-on-a-node"],
    )  # fmt: skip
    @patch("shutil.which")
    @patch("subprocess.run")
    @patch("os.path.exists")
    @patch("os.path.isdir")
    @patch("os.listdir")
    @patch("os.access")
    @patch("os.statvfs", create=True)
    @patch("media_preview_generator.logging_config.setup_logging")
    def test_load_config_succeeds_when_both_cpu_and_gpu_zero(
        self,
        mock_logging,
        mock_statvfs,
        mock_access,
        mock_listdir,
        mock_isdir,
        mock_exists,
        mock_run,
        mock_which,
        worker_groups,
        warned,
        loguru_caplog,
    ):
        """Both CPU and GPU totals zero must return a valid Config (not crash/exit)."""
        from media_preview_generator.config import clear_config_cache
        from media_preview_generator.web.settings_manager import get_settings_manager

        mock_which.return_value = "/usr/bin/ffmpeg"
        mock_run.return_value = MagicMock(returncode=0, stdout="ffmpeg version 7.0.0")

        def mock_exists_fn(path):
            return True

        def mock_listdir_fn(path):
            if "tmp" in path or path.startswith("/tmp"):
                return []
            if path.endswith("/localhost") or ("/localhost" in path and not path.endswith("Media")):
                return list("0123456789abcdef")
            if path.endswith("/Media"):
                return ["localhost"]
            return ["Cache", "Media", "Metadata", "Plug-ins", "Logs"]

        mock_exists.side_effect = mock_exists_fn
        mock_isdir.return_value = True
        mock_listdir.side_effect = mock_listdir_fn
        mock_access.return_value = True
        statvfs_result = MagicMock()
        statvfs_result.f_frsize = 4096
        statvfs_result.f_bavail = 1024 * 1024 * 250
        mock_statvfs.return_value = statvfs_result

        sm = get_settings_manager()
        sm.apply_changes(
            {
                "plex_url": "http://localhost:32400",
                "plex_token": "test_token",
                "plex_config_folder": ("/config/plex/Library/Application Support/Plex Media Server"),
                "cpu_threads": 0,
                "gpu_config": [
                    {
                        "device": "/dev/dri/foo",
                        "name": "GPU",
                        "type": "vaapi",
                        "enabled": True,
                        "workers": 0,
                        "ffmpeg_threads": 2,
                    }
                ],
                **({"worker_groups": worker_groups} if worker_groups else {}),
            }
        )
        clear_config_cache()

        config = load_config()
        assert config is not None
        assert config.gpu_threads == 0
        assert config.cpu_threads == 0
        assert ("Jobs stay pending" in loguru_caplog.text) is warned

    @pytest.mark.parametrize("over", [0, 1], ids=["at-maximum", "one-above"])
    @patch("shutil.which")
    @patch("subprocess.run")
    @patch("os.path.exists", return_value=True)
    @patch("os.path.isdir", return_value=True)
    @patch("os.listdir")
    @patch("os.access", return_value=True)
    @patch("os.statvfs", create=True)
    @patch("media_preview_generator.logging_config.setup_logging")
    def test_load_config_cpu_threads_limit_is_max_cpu_threads(
        self,
        mock_logging,
        mock_statvfs,
        mock_access,
        mock_listdir,
        mock_isdir,
        mock_exists,
        mock_run,
        mock_which,
        over,
    ):
        """The saved-count limit the web routes enforce is the one load_config enforces, so a saved maximum loads."""
        from media_preview_generator.config import MAX_CPU_THREADS, ConfigValidationError, clear_config_cache
        from media_preview_generator.web.settings_manager import get_settings_manager

        mock_which.return_value = "/usr/bin/ffmpeg"
        mock_run.return_value = MagicMock(returncode=0, stdout="ffmpeg version 7.0.0")

        def mock_listdir_fn(path):
            if "tmp" in path or path.startswith("/tmp"):
                return []
            if path.endswith("/localhost") or ("/localhost" in path and not path.endswith("Media")):
                return list("0123456789abcdef")
            if path.endswith("/Media"):
                return ["localhost"]
            return ["Cache", "Media", "Metadata", "Plug-ins", "Logs"]

        mock_listdir.side_effect = mock_listdir_fn
        mock_statvfs.return_value = MagicMock(f_frsize=4096, f_bavail=1024 * 1024 * 250)
        get_settings_manager().apply_changes(
            {
                "plex_url": "http://localhost:32400",
                "plex_token": "test_token",
                "plex_config_folder": "/config/plex/Library/Application Support/Plex Media Server",
                "cpu_threads": MAX_CPU_THREADS + over,
            }
        )
        clear_config_cache()

        if over:
            with pytest.raises(ConfigValidationError):
                load_config()
        else:
            assert load_config().cpu_threads == MAX_CPU_THREADS

    @patch("shutil.which")
    @patch("subprocess.run")
    @patch("os.path.exists")
    @patch("os.path.isdir")
    @patch("os.listdir")
    @patch("os.access")
    @patch("os.statvfs", create=True)
    @patch("media_preview_generator.logging_config.setup_logging")
    def test_load_config_scan_workers_default_auto_and_clamp(
        self,
        mock_logging,
        mock_statvfs,
        mock_access,
        mock_listdir,
        mock_isdir,
        mock_exists,
        mock_run,
        mock_which,
    ):
        """scan_workers: missing→0 (Auto), explicit kept, out-of-range clamped."""
        from media_preview_generator.config import clear_config_cache
        from media_preview_generator.web.settings_manager import get_settings_manager

        mock_which.return_value = "/usr/bin/ffmpeg"
        mock_run.return_value = MagicMock(returncode=0, stdout="ffmpeg version 7.0.0")

        def mock_listdir_fn(path):
            if "tmp" in path or path.startswith("/tmp"):
                return []
            if path.endswith("/localhost") or ("/localhost" in path and not path.endswith("Media")):
                return list("0123456789abcdef")
            if path.endswith("/Media"):
                return ["localhost"]
            return ["Cache", "Media", "Metadata", "Plug-ins", "Logs"]

        mock_exists.side_effect = lambda path: True
        mock_isdir.return_value = True
        mock_listdir.side_effect = mock_listdir_fn
        mock_access.return_value = True
        statvfs_result = MagicMock()
        statvfs_result.f_frsize = 4096
        statvfs_result.f_bavail = 1024 * 1024 * 250
        mock_statvfs.return_value = statvfs_result

        base = {
            "plex_url": "http://localhost:32400",
            "plex_token": "test_token",
            "plex_config_folder": "/config/plex/Library/Application Support/Plex Media Server",
            "cpu_threads": 1,
        }
        sm = get_settings_manager()

        # Missing key → Auto sentinel 0 (orchestrator resolves it).
        sm.apply_changes(dict(base))
        clear_config_cache()
        assert load_config().scan_workers == 0

        # Explicit value preserved.
        sm.apply_changes({**base, "scan_workers": 64})
        clear_config_cache()
        assert load_config().scan_workers == 64

        # Above the ceiling clamps to 256.
        sm.apply_changes({**base, "scan_workers": 9999})
        clear_config_cache()
        assert load_config().scan_workers == 256

        # Negative garbage falls back to Auto.
        sm.apply_changes({**base, "scan_workers": -5})
        clear_config_cache()
        assert load_config().scan_workers == 0

    @patch("shutil.which")
    @patch("subprocess.run")
    @patch("os.path.exists")
    @patch("os.path.isdir")
    @patch("os.listdir")
    @patch("os.access")
    @patch("os.statvfs", create=True)
    @patch("media_preview_generator.logging_config.setup_logging")
    def test_load_config_routing_rules_take_each_saved_switch_else_its_default(
        self,
        mock_logging,
        mock_statvfs,
        mock_access,
        mock_listdir,
        mock_isdir,
        mock_exists,
        mock_run,
        mock_which,
    ):
        """Config holds every rule's switch: a saved true or false, else the rule's default."""
        from media_preview_generator.config import clear_config_cache
        from media_preview_generator.web.settings_manager import get_settings_manager

        mock_which.return_value = "/usr/bin/ffmpeg"
        mock_run.return_value = MagicMock(returncode=0, stdout="ffmpeg version 7.0.0")
        mock_exists.side_effect = lambda path: True
        mock_isdir.return_value = True
        mock_listdir.side_effect = lambda path: [] if "tmp" in path else ["Cache", "Media", "Metadata"]
        mock_access.return_value = True
        mock_statvfs.return_value = MagicMock(f_frsize=4096, f_bavail=1024 * 1024 * 250)
        base = {
            "plex_url": "http://localhost:32400",
            "plex_token": "test_token",
            "plex_config_folder": "/config/plex/Library/Application Support/Plex Media Server",
            "cpu_threads": 1,
        }
        sm = get_settings_manager()

        defaults = {"dolby_vision": True, "hdr": False}
        for saved, expected in (
            (None, defaults),
            ("hdr", defaults),
            ({"dolby_vision": False, "hdr": True, "gone": True}, {"dolby_vision": False, "hdr": True}),
            ({"dolby_vision": "false", "hdr": 1}, defaults),
        ):
            sm.apply_changes(dict(base) if saved is None else {**base, "routing_rules": saved})
            clear_config_cache()
            assert load_config().routing_rules == expected, saved

    @patch("shutil.which")
    @patch("subprocess.run")
    @patch("os.path.exists")
    @patch("os.path.isdir")
    @patch("os.access")
    @patch("os.statvfs", create=True)
    @patch("media_preview_generator.logging_config.setup_logging")
    def test_load_config_succeeds_when_only_emby_configured(
        self,
        mock_logging,
        mock_statvfs,
        mock_access,
        mock_isdir,
        mock_exists,
        mock_run,
        mock_which,
    ):
        """An install with only an Emby/Jellyfin server (no Plex) must boot.

        Before the fix, _validate_plex_config unconditionally demanded
        PLEX_URL / PLEX_TOKEN / PLEX_CONFIG_FOLDER and an Emby-only user could
        not start the app. The new logic skips Plex validation when there is
        no Plex entry in media_servers and no legacy plex_* globals.
        """
        from media_preview_generator.config import clear_config_cache
        from media_preview_generator.web.settings_manager import get_settings_manager

        mock_which.return_value = "/usr/bin/ffmpeg"
        mock_run.return_value = MagicMock(returncode=0, stdout="ffmpeg version 7.0.0")
        mock_exists.return_value = True
        mock_isdir.return_value = True
        mock_access.return_value = True
        statvfs_result = MagicMock()
        statvfs_result.f_frsize = 4096
        statvfs_result.f_bavail = 1024 * 1024 * 250
        mock_statvfs.return_value = statvfs_result

        sm = get_settings_manager()
        sm.apply_changes(
            {
                "plex_url": "",
                "plex_token": "",
                "plex_config_folder": "",
                "media_servers": [
                    {
                        "id": "emby-1",
                        "type": "emby",
                        "name": "My Emby",
                        "url": "http://emby:8096",
                        "enabled": True,
                        "auth": {"method": "api_key", "api_key": "secret"},
                        "verify_ssl": True,
                        "timeout": 30,
                    }
                ],
                "cpu_threads": 1,
            }
        )
        clear_config_cache()

        with patch.dict("os.environ", {}, clear=True):
            config = load_config()
        assert config is not None
        assert config.cpu_threads == 1
        # Plex fields should remain empty (no Plex configured) — but no error.
        assert config.plex_url == ""
        assert config.plex_token == ""

    @pytest.mark.parametrize(
        ("settings_token", "env"),
        [
            ("stale-token", {}),
            ("", {"PLEX_TOKEN": "env-token"}),
            ("", {"PLEX_URL": "http://old-plex:32400"}),
        ],
        ids=["sign-in-token-left-in-settings", "plex-token-env-var", "plex-url-env-var"],
    )
    @patch("shutil.which", return_value="/usr/bin/ffmpeg")
    @patch("subprocess.run")
    @patch("os.path.exists", return_value=True)
    @patch("os.path.isdir", return_value=True)
    @patch("os.access", return_value=True)
    @patch("os.statvfs", create=True)
    @patch("media_preview_generator.logging_config.setup_logging")
    def test_load_config_succeeds_when_plex_removed_but_leftover_plex_values(
        self,
        mock_logging,
        mock_statvfs,
        mock_access,
        mock_isdir,
        mock_exists,
        mock_run,
        mock_which,
        settings_token,
        env,
    ):
        """#459: a Jellyfin-only install with a leftover Plex token or URL must still load.

        Sign in with Plex writes a flat plex_token that survives deleting the Plex
        server, and the Unraid template seeds PLEX_TOKEN / PLEX_URL env vars.
        """
        from media_preview_generator.config import clear_config_cache
        from media_preview_generator.web.settings_manager import get_settings_manager

        mock_run.return_value = MagicMock(returncode=0, stdout="ffmpeg version 7.0.0")
        statvfs_result = MagicMock()
        statvfs_result.f_frsize = 4096
        statvfs_result.f_bavail = 1024 * 1024 * 250
        mock_statvfs.return_value = statvfs_result

        get_settings_manager().apply_changes(
            {
                "plex_url": "",
                "plex_token": settings_token,
                "plex_config_folder": "",
                "media_servers": [
                    {
                        "id": "jf-1",
                        "type": "jellyfin",
                        "name": "My Jellyfin",
                        "url": "http://jellyfin:8096",
                        "enabled": True,
                        "auth": {"method": "api_key", "api_key": "secret"},
                    }
                ],
                "cpu_threads": 1,
            }
        )
        clear_config_cache()

        with patch.dict("os.environ", env, clear=True):
            config = load_config()

        assert config.cpu_threads == 1

    @pytest.mark.parametrize(
        ("sort_by", "expected"),
        [("newest", "newest"), ("oldest", "oldest"), ("random", "random"), ("default", "default"), ("", "newest")],
    )
    @patch("shutil.which")
    @patch("subprocess.run")
    @patch("os.path.exists")
    @patch("os.path.isdir")
    @patch("os.listdir")
    @patch("os.access")
    @patch("os.statvfs", create=True)
    @patch("media_preview_generator.logging_config.setup_logging")
    def test_load_config_accepts_processing_order(
        self,
        mock_logging,
        mock_statvfs,
        mock_access,
        mock_listdir,
        mock_isdir,
        mock_exists,
        mock_run,
        mock_which,
        sort_by,
        expected,
    ):
        """Explicit default and legacy empty values keep distinct meanings."""
        from media_preview_generator.config import clear_config_cache
        from media_preview_generator.web.settings_manager import get_settings_manager

        mock_which.return_value = "/usr/bin/ffmpeg"
        mock_run.return_value = MagicMock(returncode=0, stdout="ffmpeg version 7.0.0")
        mock_exists.return_value = True
        mock_isdir.return_value = True
        mock_listdir.side_effect = lambda path: (
            []
            if "tmp" in path or path.startswith("/tmp")
            else list("0123456789abcdef")
            if path.endswith("/localhost")
            else ["localhost"]
            if path.endswith("/Media")
            else ["Cache", "Media", "Metadata", "Plug-ins", "Logs"]
        )
        mock_access.return_value = True
        statvfs_result = MagicMock()
        statvfs_result.f_frsize = 4096
        statvfs_result.f_bavail = 1024 * 1024 * 250
        mock_statvfs.return_value = statvfs_result

        sm = get_settings_manager()
        sm.apply_changes(
            {
                "plex_url": "http://localhost:32400",
                "plex_token": "test_token",
                "plex_config_folder": "/config/plex/Library/Application Support/Plex Media Server",
                "sort_by": sort_by,
            }
        )
        clear_config_cache()

        config = load_config()
        assert config.sort_by == expected

    @patch("shutil.which")
    @patch("subprocess.run")
    @patch("os.path.exists")
    @patch("os.path.isdir")
    @patch("os.listdir")
    @patch("os.access")
    @patch("os.statvfs", create=True)
    @patch("media_preview_generator.logging_config.setup_logging")
    def test_load_config_rejects_invalid_sort_by(
        self,
        mock_logging,
        mock_statvfs,
        mock_access,
        mock_listdir,
        mock_isdir,
        mock_exists,
        mock_run,
        mock_which,
    ):
        """sort_by values outside the enum must raise ConfigValidationError."""
        from media_preview_generator.config import clear_config_cache
        from media_preview_generator.web.settings_manager import get_settings_manager

        mock_which.return_value = "/usr/bin/ffmpeg"
        mock_run.return_value = MagicMock(returncode=0, stdout="ffmpeg version 7.0.0")
        mock_exists.return_value = True
        mock_isdir.return_value = True
        mock_listdir.side_effect = lambda path: (
            []
            if "tmp" in path or path.startswith("/tmp")
            else list("0123456789abcdef")
            if path.endswith("/localhost")
            else ["localhost"]
            if path.endswith("/Media")
            else ["Cache", "Media", "Metadata", "Plug-ins", "Logs"]
        )
        mock_access.return_value = True
        statvfs_result = MagicMock()
        statvfs_result.f_frsize = 4096
        statvfs_result.f_bavail = 1024 * 1024 * 250
        mock_statvfs.return_value = statvfs_result

        sm = get_settings_manager()
        sm.apply_changes(
            {
                "plex_url": "http://localhost:32400",
                "plex_token": "test_token",
                "plex_config_folder": "/config/plex/Library/Application Support/Plex Media Server",
                "sort_by": "bogus",
            }
        )
        clear_config_cache()

        with pytest.raises(ConfigValidationError):
            load_config()

    @patch("shutil.which")
    @patch("media_preview_generator.logging_config.setup_logging")
    def test_load_config_missing_plex_url(self, mock_logging, mock_which):
        """Test error when PLEX_URL is missing."""
        mock_which.return_value = "/usr/bin/ffmpeg"

        args = SimpleNamespace(
            plex_url=None,
            plex_token="token",
            plex_config_folder="/config/plex",
            plex_timeout=None,
            plex_libraries=None,
            plex_local_videos_path_mapping=None,
            plex_videos_path_mapping=None,
            plex_bif_frame_interval=None,
            thumbnail_quality=None,
            regenerate_thumbnails=False,
            gpu_threads=None,
            cpu_threads=None,
            gpu_config=None,
            tmp_folder=None,
            log_level=None,
        )

        env = _set_test_env(None, args)
        with patch.dict("os.environ", env, clear=False):
            with pytest.raises(ConfigValidationError):
                load_config()

    @patch("shutil.which")
    @patch("media_preview_generator.logging_config.setup_logging")
    def test_load_config_missing_plex_token(self, mock_logging, mock_which):
        """Test error when PLEX_TOKEN is missing."""
        mock_which.return_value = "/usr/bin/ffmpeg"

        args = SimpleNamespace(
            plex_url="http://localhost:32400",
            plex_token=None,
            plex_config_folder="/config/plex",
            plex_timeout=None,
            plex_libraries=None,
            plex_local_videos_path_mapping=None,
            plex_videos_path_mapping=None,
            plex_bif_frame_interval=None,
            thumbnail_quality=None,
            regenerate_thumbnails=False,
            gpu_threads=None,
            cpu_threads=None,
            gpu_config=None,
            tmp_folder=None,
            log_level=None,
        )

        env = _set_test_env(None, args)
        with patch.dict("os.environ", env, clear=False):
            with pytest.raises(ConfigValidationError):
                load_config()

    @patch("shutil.which")
    @patch("media_preview_generator.config.load_dotenv")
    @patch("media_preview_generator.logging_config.setup_logging")
    def test_load_config_missing_config_folder(self, mock_logging, mock_load_dotenv, mock_which):
        """Test error when config folder is missing."""
        mock_which.return_value = "/usr/bin/ffmpeg"
        # Prevent load_dotenv from repopulating os.environ so missing_params is triggered
        mock_load_dotenv.return_value = None

        args = SimpleNamespace(
            plex_url="http://localhost:32400",
            plex_token="token",
            plex_config_folder=None,
            plex_timeout=None,
            plex_libraries=None,
            plex_local_videos_path_mapping=None,
            plex_videos_path_mapping=None,
            plex_bif_frame_interval=None,
            thumbnail_quality=None,
            regenerate_thumbnails=False,
            gpu_threads=None,
            cpu_threads=None,
            gpu_config=None,
            tmp_folder=None,
            log_level=None,
        )

        env = _set_test_env(None, args)
        with patch.dict("os.environ", env, clear=False):
            with pytest.raises(ConfigValidationError):
                load_config()

    @patch("shutil.which")
    @patch("subprocess.run")
    @patch("os.path.exists")
    @patch("media_preview_generator.config.load_dotenv")
    @patch("media_preview_generator.logging_config.setup_logging")
    def test_load_config_invalid_path(self, mock_logging, mock_load_dotenv, mock_exists, mock_run, mock_which):
        """Test error when config folder doesn't exist."""
        mock_which.return_value = "/usr/bin/ffmpeg"
        mock_run.return_value = MagicMock(returncode=0, stdout="ffmpeg version 7.0.0")
        mock_exists.return_value = False

        args = SimpleNamespace(
            plex_url="http://localhost:32400",
            plex_token="token",
            plex_config_folder="/nonexistent/path",
            plex_timeout=None,
            plex_libraries=None,
            plex_local_videos_path_mapping=None,
            plex_videos_path_mapping=None,
            plex_bif_frame_interval=None,
            thumbnail_quality=None,
            regenerate_thumbnails=False,
            gpu_threads=None,
            cpu_threads=None,
            gpu_config=None,
            tmp_folder=None,
            log_level=None,
        )

        env = _set_test_env(None, args)
        with patch.dict("os.environ", env, clear=False):
            with pytest.raises(ConfigValidationError):
                load_config()

    @patch("shutil.which")
    @patch("subprocess.run")
    @patch("os.listdir")
    @patch("os.path.isdir")
    @patch("os.path.exists")
    @patch("media_preview_generator.logging_config.setup_logging")
    def test_load_config_invalid_plex_structure(
        self, mock_logging, mock_exists, mock_isdir, mock_listdir, mock_run, mock_which
    ):
        """Test error when folder doesn't have Plex structure."""
        mock_which.return_value = "/usr/bin/ffmpeg"
        mock_run.return_value = MagicMock(returncode=0, stdout="ffmpeg version 7.0.0")
        mock_exists.return_value = True
        mock_isdir.return_value = True
        mock_listdir.return_value = ["random", "folders"]  # Missing Cache and Media

        args = SimpleNamespace(
            plex_url="http://localhost:32400",
            plex_token="token",
            plex_config_folder="/wrong/folder",
            plex_timeout=None,
            plex_libraries=None,
            plex_local_videos_path_mapping=None,
            plex_videos_path_mapping=None,
            plex_bif_frame_interval=None,
            thumbnail_quality=None,
            regenerate_thumbnails=False,
            gpu_threads=None,
            cpu_threads=None,
            gpu_config=None,
            tmp_folder=None,
            log_level=None,
        )

        env = _set_test_env(None, args)
        with patch.dict("os.environ", env, clear=False):
            with pytest.raises(ConfigValidationError):
                load_config()

    @patch("shutil.which")
    @patch("subprocess.run")
    @patch("os.statvfs", create=True)
    @patch("os.access")
    @patch("os.listdir")
    @patch("os.path.isdir")
    @patch("os.path.exists")
    @patch("media_preview_generator.logging_config.setup_logging")
    def test_load_config_validates_numeric_ranges(
        self,
        mock_logging,
        mock_exists,
        mock_isdir,
        mock_listdir,
        mock_access,
        mock_statvfs,
        mock_run,
        mock_which,
    ):
        """Test validation of numeric ranges."""
        mock_which.return_value = "/usr/bin/ffmpeg"
        mock_run.return_value = MagicMock(returncode=0)
        mock_exists.return_value = True
        mock_isdir.return_value = True
        mock_listdir.side_effect = lambda path: (
            ["Cache", "Media"] if "Plex Media Server" in path else ["0", "1", "2", "a", "b", "c"]
        )
        mock_access.return_value = True
        statvfs_result = MagicMock()
        statvfs_result.f_frsize = 4096
        statvfs_result.f_bavail = 1024 * 1024 * 250
        mock_statvfs.return_value = statvfs_result

        args = SimpleNamespace(
            plex_url="http://localhost:32400",
            plex_token="token",
            plex_config_folder=("/config/plex/Library/Application Support/Plex Media Server"),
            plex_timeout=None,
            plex_libraries=None,
            plex_local_videos_path_mapping=None,
            plex_videos_path_mapping=None,
            plex_bif_frame_interval=100,  # Invalid: > 60
            thumbnail_quality=None,
            regenerate_thumbnails=False,
            gpu_threads=None,
            cpu_threads=None,
            gpu_config=None,
            tmp_folder="/tmp/media_preview_generator",
            log_level=None,
        )

        env = _set_test_env(None, args)
        with patch.dict("os.environ", env, clear=False):
            with pytest.raises(ConfigValidationError):
                load_config()

    @patch("shutil.which")
    @patch("subprocess.run")
    @patch("os.statvfs", create=True)
    @patch("os.access")
    @patch("os.listdir")
    @patch("os.path.isdir")
    @patch("os.path.exists")
    @patch("media_preview_generator.logging_config.setup_logging")
    def test_load_config_validates_thread_counts(
        self,
        mock_logging,
        mock_exists,
        mock_isdir,
        mock_listdir,
        mock_access,
        mock_statvfs,
        mock_run,
        mock_which,
    ):
        """Test validation of thread counts."""
        mock_which.return_value = "/usr/bin/ffmpeg"
        mock_run.return_value = MagicMock(returncode=0)
        mock_exists.return_value = True
        mock_isdir.return_value = True
        mock_listdir.side_effect = lambda path: (
            ["Cache", "Media"] if "Plex Media Server" in path else ["0", "1", "a", "b"]
        )
        mock_access.return_value = True
        statvfs_result = MagicMock()
        statvfs_result.f_frsize = 4096
        statvfs_result.f_bavail = 1024 * 1024 * 250
        mock_statvfs.return_value = statvfs_result

        args = SimpleNamespace(
            plex_url="http://localhost:32400",
            plex_token="token",
            plex_config_folder=("/config/plex/Library/Application Support/Plex Media Server"),
            plex_timeout=None,
            plex_libraries=None,
            plex_local_videos_path_mapping=None,
            plex_videos_path_mapping=None,
            plex_bif_frame_interval=None,
            thumbnail_quality=None,
            regenerate_thumbnails=False,
            gpu_threads=70,  # Invalid: > 64
            cpu_threads=None,
            gpu_config=None,
            tmp_folder="/tmp/media_preview_generator",
            log_level=None,
        )

        env = _set_test_env(None, args)
        with patch.dict("os.environ", env, clear=False):
            with pytest.raises(ConfigValidationError):
                load_config()

    @patch("shutil.which")
    @patch("subprocess.run")
    @patch("os.statvfs", create=True)
    @patch("os.access")
    @patch("os.listdir")
    @patch("os.path.isdir")
    @patch("os.path.exists")
    @patch("media_preview_generator.logging_config.setup_logging")
    def test_load_config_validates_ffmpeg_threads(
        self,
        mock_logging,
        mock_exists,
        mock_isdir,
        mock_listdir,
        mock_access,
        mock_statvfs,
        mock_run,
        mock_which,
    ):
        """Test validation rejects ffmpeg_threads outside 0-32."""
        mock_which.return_value = "/usr/bin/ffmpeg"
        mock_run.return_value = MagicMock(returncode=0)
        mock_exists.return_value = True
        mock_isdir.return_value = True
        mock_listdir.side_effect = lambda path: (
            ["Cache", "Media"] if "Plex Media Server" in path else ["0", "1", "a", "b"]
        )
        mock_access.return_value = True
        statvfs_result = MagicMock()
        statvfs_result.f_frsize = 4096
        statvfs_result.f_bavail = 1024 * 1024 * 250
        mock_statvfs.return_value = statvfs_result

        args = SimpleNamespace(
            plex_url="http://localhost:32400",
            plex_token="token",
            plex_config_folder=("/config/plex/Library/Application Support/Plex Media Server"),
            plex_timeout=None,
            plex_libraries=None,
            plex_local_videos_path_mapping=None,
            plex_videos_path_mapping=None,
            plex_bif_frame_interval=None,
            thumbnail_quality=None,
            regenerate_thumbnails=False,
            gpu_threads=None,
            cpu_threads=None,
            ffmpeg_threads=50,  # Invalid: > 32
            gpu_config=None,
            tmp_folder="/tmp/media_preview_generator",
            log_level=None,
        )

        env = _set_test_env(None, args)
        with patch.dict("os.environ", env, clear=False):
            with pytest.raises(ConfigValidationError):
                load_config()

    @patch("shutil.which")
    @patch("subprocess.run")
    @patch("os.statvfs", create=True)
    @patch("os.access")
    @patch("os.listdir")
    @patch("os.path.isdir")
    @patch("os.path.exists")
    @patch("os.makedirs")
    @patch("media_preview_generator.logging_config.setup_logging")
    def test_load_config_tmp_folder_auto_creation(
        self,
        mock_logging,
        mock_makedirs,
        mock_exists,
        mock_isdir,
        mock_listdir,
        mock_access,
        mock_statvfs,
        mock_run,
        mock_which,
    ):
        """Test that temp folder is auto-created if it doesn't exist."""
        mock_which.return_value = "/usr/bin/ffmpeg"
        mock_run.return_value = MagicMock(returncode=0, stdout="ffmpeg version 7.0.0")

        # Mock that tmp_folder doesn't exist initially, but plex_config_folder does
        def mock_exists_side_effect(path):
            if path == "/tmp/media_preview_generator":
                return False  # tmp folder doesn't exist
            return True  # other paths exist

        def mock_listdir_fn(path):
            if "tmp" in path or path.startswith("/tmp"):
                return []
            elif path.endswith("/localhost") or "/localhost" in path and not path.endswith("Media"):
                return [
                    "0",
                    "1",
                    "2",
                    "3",
                    "4",
                    "5",
                    "6",
                    "7",
                    "8",
                    "9",
                    "a",
                    "b",
                    "c",
                    "d",
                    "e",
                    "f",
                ]
            elif path.endswith("/Media"):
                return ["localhost"]
            else:
                return ["Cache", "Media", "Metadata", "Plug-ins", "Logs"]

        mock_exists.side_effect = mock_exists_side_effect
        mock_isdir.return_value = True
        mock_listdir.side_effect = mock_listdir_fn
        mock_access.return_value = True

        # Mock statvfs for disk space check
        mock_stat = MagicMock()
        mock_stat.f_frsize = 4096
        mock_stat.f_bavail = 1024 * 1024  # Plenty of space
        mock_statvfs.return_value = mock_stat

        args = SimpleNamespace(
            plex_url="http://localhost:32400",
            plex_token="token",
            plex_config_folder="/config/plex",
            tmp_folder="/tmp/media_preview_generator",
            plex_timeout=None,
            plex_libraries=None,
            plex_local_videos_path_mapping=None,
            plex_videos_path_mapping=None,
            plex_bif_frame_interval=None,
            thumbnail_quality=None,
            regenerate_thumbnails=False,
            gpu_threads=None,
            cpu_threads=None,
            gpu_config=None,
            log_level=None,
        )

        env = _set_test_env(None, args)
        with patch.dict("os.environ", env, clear=False):
            config = load_config()

        # Should succeed and create the folder
        assert config is not None
        assert config.tmp_folder_created_by_us is True
        mock_makedirs.assert_called_once_with("/tmp/media_preview_generator", exist_ok=True)

    @patch("shutil.which")
    @patch("subprocess.run")
    @patch("os.statvfs", create=True)
    @patch("os.access")
    @patch("os.listdir")
    @patch("os.path.isdir")
    @patch("os.path.exists")
    @patch("media_preview_generator.logging_config.setup_logging")
    def test_load_config_tmp_folder_not_empty(
        self,
        mock_logging,
        mock_exists,
        mock_isdir,
        mock_listdir,
        mock_access,
        mock_statvfs,
        mock_run,
        mock_which,
    ):
        """Test that config loads successfully even if tmp folder is not empty."""
        mock_which.return_value = "/usr/bin/ffmpeg"
        mock_run.return_value = MagicMock(returncode=0, stdout="ffmpeg version 7.0.0")

        def mock_exists_side_effect(path):
            return True  # All paths exist

        def mock_listdir_side_effect(path):
            if path == "/tmp/media_preview_generator":
                return [
                    "file1.txt",
                    "file2.txt",
                ]  # tmp folder has contents - should be OK
            elif path.endswith("/localhost") or "/localhost" in path and not path.endswith("Media"):
                return [
                    "0",
                    "1",
                    "2",
                    "3",
                    "4",
                    "5",
                    "6",
                    "7",
                    "8",
                    "9",
                    "a",
                    "b",
                    "c",
                    "d",
                    "e",
                    "f",
                ]
            elif path.endswith("/Media"):
                return ["localhost"]
            else:
                return ["Cache", "Media", "Metadata", "Plug-ins", "Logs"]

        mock_exists.side_effect = mock_exists_side_effect
        mock_isdir.return_value = True
        mock_listdir.side_effect = mock_listdir_side_effect
        mock_access.return_value = True

        # Mock statvfs for disk space check
        mock_stat = MagicMock()
        mock_stat.f_frsize = 4096
        mock_stat.f_bavail = 1024 * 1024  # Plenty of space
        mock_statvfs.return_value = mock_stat

        args = SimpleNamespace(
            plex_url="http://localhost:32400",
            plex_token="token",
            plex_config_folder="/config/plex",
            tmp_folder="/tmp/media_preview_generator",
            plex_timeout=None,
            plex_libraries=None,
            plex_local_videos_path_mapping=None,
            plex_videos_path_mapping=None,
            plex_bif_frame_interval=None,
            thumbnail_quality=None,
            regenerate_thumbnails=False,
            gpu_threads=None,
            cpu_threads=None,
            gpu_config=None,
            log_level=None,
        )

        env = _set_test_env(None, args)
        with patch.dict("os.environ", env, clear=False):
            config = load_config()

        # Should succeed even though tmp folder is not empty
        assert config is not None
        assert config.tmp_folder == "/tmp/media_preview_generator"

    @patch("shutil.which")
    @patch("media_preview_generator.logging_config.setup_logging")
    def test_load_config_ffmpeg_not_found(self, mock_logging, mock_which):
        """Test error when FFmpeg is not found."""
        mock_which.return_value = None

        args = SimpleNamespace(
            plex_url="http://localhost:32400",
            plex_token="token",
            plex_config_folder="/config/plex",
            plex_timeout=None,
            plex_libraries=None,
            plex_local_videos_path_mapping=None,
            plex_videos_path_mapping=None,
            plex_bif_frame_interval=None,
            thumbnail_quality=None,
            regenerate_thumbnails=False,
            gpu_threads=None,
            cpu_threads=None,
            gpu_config=None,
            tmp_folder=None,
            log_level=None,
        )

        env = _set_test_env(None, args)
        with patch.dict("os.environ", env, clear=False):
            with pytest.raises(ConfigValidationError, match="FFmpeg is not installed"):
                load_config()

    @patch("shutil.which")
    @patch("subprocess.run")
    @patch("os.statvfs", create=True)
    @patch("os.access")
    @patch("os.listdir")
    @patch("os.path.isdir")
    @patch("os.path.exists")
    @patch("media_preview_generator.utils.is_docker_environment")
    @patch("media_preview_generator.logging_config.setup_logging")
    def test_load_config_docker_environment(
        self,
        mock_logging,
        mock_docker,
        mock_exists,
        mock_isdir,
        mock_listdir,
        mock_access,
        mock_statvfs,
        mock_run,
        mock_which,
    ):
        """Test Docker-specific error messages."""
        mock_docker.return_value = True
        mock_which.return_value = "/usr/bin/ffmpeg"
        mock_run.return_value = MagicMock(returncode=0, stdout="ffmpeg version 7.0.0")

        # Setup filesystem mocks (even though we expect early failure)
        mock_exists.return_value = True
        mock_isdir.return_value = True
        mock_listdir.return_value = ["Cache", "Media"]
        mock_access.return_value = True
        statvfs_result = MagicMock()
        statvfs_result.f_frsize = 4096
        statvfs_result.f_bavail = 1024 * 1024 * 250  # 1GB+ free
        mock_statvfs.return_value = statvfs_result

        args = SimpleNamespace(
            plex_url=None,  # Missing required field
            plex_token="token",
            plex_config_folder="/config/plex",
            plex_timeout=None,
            plex_libraries=None,
            plex_local_videos_path_mapping=None,
            plex_videos_path_mapping=None,
            plex_bif_frame_interval=None,
            thumbnail_quality=None,
            regenerate_thumbnails=False,
            gpu_threads=None,
            cpu_threads=None,
            gpu_config=None,
            tmp_folder=None,
            log_level=None,
        )

        env = _set_test_env(None, args)
        with patch.dict("os.environ", env, clear=False):
            with pytest.raises(ConfigValidationError):
                load_config()

    @patch("shutil.which")
    @patch("subprocess.run")
    @patch("os.statvfs", create=True)
    @patch("os.access")
    @patch("os.listdir")
    @patch("os.path.isdir")
    @patch("os.path.exists")
    @patch("media_preview_generator.logging_config.setup_logging")
    def test_load_config_comma_separated_libraries(
        self,
        mock_logging,
        mock_exists,
        mock_isdir,
        mock_listdir,
        mock_access,
        mock_statvfs,
        mock_run,
        mock_which,
    ):
        """Test parsing comma-separated library list."""
        mock_which.return_value = "/usr/bin/ffmpeg"
        mock_run.return_value = MagicMock(returncode=0, stdout="ffmpeg version 7.0.0")
        mock_exists.return_value = True
        mock_isdir.return_value = True

        def mock_listdir_fn(path):
            # Check the specific path to determine what to return
            if "tmp" in path or path.startswith("/tmp"):
                # Tmp folder should be empty or not exist
                return []
            elif path.endswith("/localhost") or "/localhost" in path and not path.endswith("Media"):
                # Inside localhost directory - return hex folders
                return [
                    "0",
                    "1",
                    "2",
                    "3",
                    "4",
                    "5",
                    "6",
                    "7",
                    "8",
                    "9",
                    "a",
                    "b",
                    "c",
                    "d",
                    "e",
                    "f",
                ]
            elif path.endswith("/Media"):
                # Inside Media directory - return localhost
                return ["localhost"]
            else:
                # Top-level Plex directory - return standard folders
                return ["Cache", "Media", "Metadata", "Plug-ins", "Logs"]

        mock_listdir.side_effect = mock_listdir_fn
        mock_access.return_value = True
        statvfs_result = MagicMock()
        statvfs_result.f_frsize = 4096
        statvfs_result.f_bavail = 1024 * 1024 * 250
        mock_statvfs.return_value = statvfs_result

        args = SimpleNamespace(
            plex_url="http://localhost:32400",
            plex_token="token",
            plex_config_folder="/config/plex/Library/Application Support/Plex Media Server",
            plex_timeout=None,
            plex_libraries="Movies, TV Shows, Anime",
            plex_local_videos_path_mapping=None,
            plex_videos_path_mapping=None,
            plex_bif_frame_interval=None,
            thumbnail_quality=None,
            regenerate_thumbnails=False,
            gpu_threads=None,
            cpu_threads=None,
            gpu_config=None,
            tmp_folder="/tmp/media_preview_generator",
            log_level=None,
        )

        env = _set_test_env(None, args)
        with patch.dict("os.environ", env, clear=False):
            config = load_config()

        assert config is not None
        assert "movies" in config.plex_libraries
        assert "tv shows" in config.plex_libraries
        assert "anime" in config.plex_libraries


class TestValidateProcessingThreadTotals:
    """Thread total helpers used by settings API validation."""

    def test_warns_zero_cpu_and_zero_gpu_workers(self):
        ok, msg = validate_processing_thread_totals(
            {
                "cpu_threads": 0,
                "gpu_config": [
                    {
                        "device": "/dev/dri/foo",
                        "enabled": True,
                        "workers": 0,
                    }
                ],
            }
        )
        assert ok is False
        assert "pending" in msg.lower()

    def test_accepts_zero_workers_here_when_a_node_has_some(self):
        node_group = {
            "id": "n",
            "name": "Nodes",
            "enabled": True,
            "availability": {"mode": "always", "windows": []},
            "members": [
                {"id": "g", "resource": "gpu", "device": "cuda:0", "count": 1, "job_types": ["previews"], "node": "x"}
            ],
        }
        assert validate_processing_thread_totals({"worker_groups": [node_group]}) == (True, "")
        assert validate_processing_thread_totals({"worker_groups": [{**node_group, "enabled": False}]})[0] is False

    def test_accepts_zero_cpu_when_gpu_has_workers(self):
        ok, msg = validate_processing_thread_totals(
            {
                "cpu_threads": 0,
                "gpu_config": [
                    {
                        "device": "/dev/dri/foo",
                        "enabled": True,
                        "workers": 1,
                    }
                ],
            }
        )
        assert ok is True
        assert msg == ""

    def test_thread_totals_match_gpu_config_sum(self):
        gpu_t, cpu_t = thread_totals_from_ui_settings(
            {
                "cpu_threads": 2,
                "gpu_config": [
                    {"device": "/a", "enabled": True, "workers": 2},
                    {"device": "/b", "enabled": False, "workers": 5},
                ],
            }
        )
        assert gpu_t == 2
        assert cpu_t == 2


class TestResolveFfmpegPath:
    """Tests for _resolve_ffmpeg_path() binary-selection precedence."""

    @pytest.mark.parametrize(
        "jellyfin_exists, jellyfin_executable, which_returns, expected",
        [
            # Jellyfin FFmpeg present and executable — always wins.
            (True, True, "/usr/bin/ffmpeg", "/usr/lib/jellyfin-ffmpeg/ffmpeg"),
            # Jellyfin path exists but is not executable — fall through to PATH.
            (True, False, "/usr/bin/ffmpeg", "/usr/bin/ffmpeg"),
            # Jellyfin missing — fall through to PATH.
            (False, False, "/usr/bin/ffmpeg", "/usr/bin/ffmpeg"),
            # Nothing found — return None for the caller to error on.
            (False, False, None, None),
        ],
    )
    def test_resolve_ffmpeg_path_precedence(
        self,
        monkeypatch,
        jellyfin_exists,
        jellyfin_executable,
        which_returns,
        expected,
    ):
        from media_preview_generator.config import (
            _JELLYFIN_FFMPEG_PATH,
            _resolve_ffmpeg_path,
        )

        def fake_isfile(p):
            return p == _JELLYFIN_FFMPEG_PATH and jellyfin_exists

        def fake_access(p, mode):
            return p == _JELLYFIN_FFMPEG_PATH and jellyfin_executable

        monkeypatch.setattr("media_preview_generator.config.os.path.isfile", fake_isfile)
        monkeypatch.setattr("media_preview_generator.config.os.access", fake_access)
        monkeypatch.setattr("media_preview_generator.config.shutil.which", lambda name: which_returns)

        assert _resolve_ffmpeg_path() == expected


class TestDockerHelp:
    """Test docker help rendering."""

    @patch("media_preview_generator.config.logger.info")
    def test_show_docker_help_logs_key_sections(self, mock_info):
        """Ensure Docker help prints required guidance lines."""
        show_docker_help()
        logged_lines = [call.args[0] for call in mock_info.call_args_list]
        assert any("Docker environment detected" in line for line in logged_lines)
        assert any("One-time seed environment variables" in line for line in logged_lines)
        assert any("Infrastructure environment variables" in line for line in logged_lines)


class TestThumbnailIntervalAlias:
    """Phase G: ``thumbnail_interval`` is the vendor-neutral name for what
    was historically ``plex_bif_frame_interval``. The two attributes must
    round-trip and stay in sync."""

    def _make_config(self, **overrides):
        from media_preview_generator.config import Config

        defaults = dict(
            plex_url="http://test:32400",
            plex_token="t",
            plex_timeout=30,
            plex_verify_ssl=True,
            plex_libraries=[],
            plex_config_folder="/plex",
            plex_local_videos_path_mapping="",
            plex_videos_path_mapping="",
            path_mappings=[],
            plex_bif_frame_interval=10,
            thumbnail_quality=4,
            regenerate_thumbnails=False,
            sort_by=None,
            gpu_threads=0,
            cpu_threads=1,
            ffmpeg_threads=2,
            tmp_folder="/tmp",
            tmp_folder_created_by_us=False,
            ffmpeg_path="/usr/bin/ffmpeg",
            log_level="INFO",
        )
        defaults.update(overrides)
        return Config(**defaults)

    def test_alias_returns_underlying_field(self):
        cfg = self._make_config(plex_bif_frame_interval=7)
        assert cfg.thumbnail_interval == 7

    def test_alias_setter_propagates_to_underlying_field(self):
        cfg = self._make_config(plex_bif_frame_interval=10)
        cfg.thumbnail_interval = 5
        assert cfg.plex_bif_frame_interval == 5
        assert cfg.thumbnail_interval == 5

    def test_alias_setter_coerces_to_int(self):
        cfg = self._make_config(plex_bif_frame_interval=10)
        cfg.thumbnail_interval = "12"  # type: ignore[assignment]
        assert cfg.plex_bif_frame_interval == 12
        assert isinstance(cfg.plex_bif_frame_interval, int)


class TestWorkerGroupPeakWithinLoadConfigLimits:
    """Worker-group peaks become cpu/gpu_threads, so load_config must accept every peak the groups allow."""

    @pytest.mark.parametrize(("cpu", "gpu"), [(64, 0), (0, 64), (64, 64)])
    def test_accepts_the_group_maximum(self, cpu, gpu):
        from media_preview_generator.config.validation import _validate_thread_config

        errors: list[str] = []
        _validate_thread_config(gpu, cpu, 2, errors)

        assert errors == []

    @pytest.mark.parametrize(("cpu", "gpu", "fragment"), [(65, 0, "CPU workers"), (0, 65, "GPU workers")])
    def test_rejects_above_the_group_maximum(self, cpu, gpu, fragment):
        from media_preview_generator.config.validation import _validate_thread_config

        errors: list[str] = []
        _validate_thread_config(gpu, cpu, 2, errors)

        assert any(fragment in e and "between 0 and 64" in e for e in errors)


class TestNfdPathMapping:
    """A macOS-origin (NFD) path under an NFC prefix with accents maps without losing characters."""

    def test_nfd_path_maps_to_the_right_remainder(self):
        import unicodedata

        from media_preview_generator.config import expand_path_mapping_candidates, path_to_canonical_local

        prefix = "/données"
        nfd_path = unicodedata.normalize("NFD", "/données/Film.mkv")
        assert len(nfd_path) != len("/données/Film.mkv")
        mappings = [{"remote_prefix": prefix, "local_prefix": "/media", "webhook_prefixes": []}]

        assert path_to_canonical_local(nfd_path, mappings) == "/media/Film.mkv"
        assert "/media/Film.mkv" in expand_path_mapping_candidates(nfd_path, mappings)
