"""
Tests for version_check.py module.

Tests version parsing and GitHub API interaction.
"""

from unittest.mock import MagicMock, patch

import pytest
import requests
from loguru import logger

from media_preview_generator.web.version_check import (
    get_branch_head_sha,
    get_current_version,
    get_latest_github_release,
    parse_version,
)


class TestGetCurrentVersion:
    """Test getting current version.

    The function tries 3 sources in order:
      1. ``from . import __version__`` (set by setuptools-scm at build time)
      2. ``importlib.metadata.version("media-preview-generator")``
      3. Fallback ``"0.0.0"``

    These tests force each branch and assert the return value, instead of
    just asserting a string came back (which would pass even on a complete
    breakage of all 3 sources).
    """

    def test_returns_package_version_when_dunder_version_present(self, monkeypatch):
        """Branch 1: __version__ attribute exists ⇒ returned verbatim."""
        import media_preview_generator as pkg

        monkeypatch.setattr(pkg, "__version__", "9.9.9-test", raising=False)
        assert get_current_version() == "9.9.9-test"

    def test_falls_back_to_importlib_metadata_when_dunder_missing(self, monkeypatch):
        """Branch 2: __version__ missing ⇒ importlib.metadata.version() used."""
        import importlib.metadata

        import media_preview_generator as pkg

        monkeypatch.delattr(pkg, "__version__", raising=False)
        monkeypatch.setattr(importlib.metadata, "version", lambda name: "5.4.3")
        assert get_current_version() == "5.4.3"

    def test_falls_back_to_zero_zero_zero_when_all_sources_fail(self, monkeypatch):
        """Branch 3: both sources fail ⇒ "0.0.0" sentinel returned."""
        import importlib.metadata

        import media_preview_generator as pkg

        monkeypatch.delattr(pkg, "__version__", raising=False)

        def boom(_name):
            raise importlib.metadata.PackageNotFoundError("not installed")

        monkeypatch.setattr(importlib.metadata, "version", boom)
        assert get_current_version() == "0.0.0"


class TestParseVersion:
    """Test version string parsing."""

    def test_parse_version_valid(self):
        """Test parsing valid version string."""
        version = parse_version("2.0.0")
        assert version == (2, 0, 0)

    def test_parse_version_with_v_prefix(self):
        """Test parsing version with 'v' prefix."""
        version = parse_version("v2.0.0")
        assert version == (2, 0, 0)

    def test_parse_version_with_metadata(self):
        """Test parsing version with metadata."""
        version = parse_version("2.0.0-alpha+build123")
        assert version == (2, 0, 0)

    def test_parse_version_with_local_identifier(self):
        """Test parsing version with local identifier (PEP 440)."""
        version = parse_version("0.0.0+unknown")
        assert version == (0, 0, 0)

        version = parse_version("2.3.1.dev5+g1234abc")
        assert version == (2, 3, 1)

    def test_parse_version_invalid(self):
        """Test error on invalid version format."""
        with pytest.raises(ValueError):
            parse_version("invalid")

        with pytest.raises(ValueError):
            parse_version("2.0")

        with pytest.raises(ValueError):
            parse_version("2.0.0.1")


_REPO = "https://api.github.com/repos/stevezau/media_preview_generator"

_LOOKUPS = [
    pytest.param(get_latest_github_release, {"tag_name": ""}, id="release"),
    pytest.param(lambda: get_branch_head_sha("dev"), {"commit": {"sha": ""}}, id="branch-head"),
]


def _answer(body: object) -> MagicMock:
    response = MagicMock()
    response.json.return_value = body
    return response


def _error_status(status: int, headers: dict[str, str] | None = None) -> MagicMock:
    response = MagicMock(status_code=status, headers=headers or {})
    response.raise_for_status.side_effect = requests.exceptions.HTTPError(response=response)
    return response


@pytest.fixture
def records():
    seen: list[tuple[str, str]] = []
    sink = logger.add(lambda m: seen.append((m.record["level"].name, m.record["message"])), level=0)
    yield seen
    logger.remove(sink)


def _above_debug(records: list[tuple[str, str]]) -> list[str]:
    return [level for level, _ in records if level not in ("TRACE", "DEBUG")]


class TestGetLatestGitHubRelease:
    """Test GitHub API interaction."""

    @patch("requests.get")
    def test_get_latest_github_release(self, mock_get):
        """Test fetching latest release from GitHub."""
        mock_get.return_value = _answer({"tag_name": "v2.1.0"})

        assert get_latest_github_release() == "v2.1.0"
        assert mock_get.call_args.args == (f"{_REPO}/releases/latest",)
        assert mock_get.call_args.kwargs["timeout"] == 3


class TestGetBranchHeadSha:
    """Test get_branch_head_sha function."""

    @patch("requests.get")
    def test_returns_sha_on_success(self, mock_get):
        mock_get.return_value = _answer({"commit": {"sha": "abc1234567890abcdef1234567890abcdef123456"}})

        assert get_branch_head_sha("main") == "abc1234567890abcdef1234567890abcdef123456"
        assert mock_get.call_args.args == (f"{_REPO}/branches/main",)
        assert mock_get.call_args.kwargs["timeout"] == 3

    @pytest.mark.parametrize("body", [{}, {"commit": None}, []], ids=["no-commit", "null-commit", "not-an-object"])
    def test_returns_none_for_an_odd_body(self, body, records):
        with patch("requests.get", return_value=_answer(body)):
            assert get_branch_head_sha("dev") is None

        assert _above_debug(records) == []


@pytest.mark.parametrize(("lookup", "empty_body"), _LOOKUPS)
class TestFailedLookup:
    """Both lookups answer None, and only an unexpected error is worth more than a debug line."""

    def test_network_failure(self, lookup, empty_body, records):
        with patch("requests.get", side_effect=requests.exceptions.ConnectionError("No connection")):
            assert lookup() is None

        assert _above_debug(records) == []

    def test_http_error_status(self, lookup, empty_body, records):
        with patch("requests.get", return_value=_error_status(500)):
            assert lookup() is None

        assert _above_debug(records) == []

    def test_empty_value(self, lookup, empty_body, records):
        with patch("requests.get", return_value=_answer(empty_body)):
            assert lookup() is None

        assert _above_debug(records) == []

    def test_unexpected_error_warns_once(self, lookup, empty_body, records):
        with patch("requests.get", side_effect=RuntimeError("unexpected")):
            assert lookup() is None

        assert _above_debug(records) == ["WARNING"]

    @pytest.mark.parametrize(
        ("status", "headers", "rate_limited"),
        [
            (429, {}, True),
            (403, {"x-ratelimit-remaining": "0"}, True),
            (403, {"retry-after": "60"}, True),
            (403, {"x-ratelimit-remaining": "41"}, False),
        ],
        ids=["429", "403-primary-limit", "403-secondary-limit", "403-refused"],
    )
    def test_rate_limit_is_named(self, lookup, empty_body, records, status, headers, rate_limited):
        with patch("requests.get", return_value=_error_status(status, headers)):
            assert lookup() is None

        assert any("rate limit" in message for _, message in records) is rate_limited
