"""
Tests for version_check.py module.

Tests version parsing and GitHub API interaction.
"""

from unittest.mock import MagicMock, patch

import pytest
import requests

from media_preview_generator.version_check import (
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


def _http_error(status: int) -> requests.exceptions.HTTPError:
    response = MagicMock()
    response.status_code = status
    return requests.exceptions.HTTPError(response=response)


def _failure_cases(empty_body: dict) -> list:
    """What GitHub, the network or a bad answer can do to a lookup; each one makes it answer None."""
    bad_status = MagicMock()
    bad_status.raise_for_status.side_effect = _http_error(429)
    empty = MagicMock()
    empty.json.return_value = empty_body
    broken_json = MagicMock()
    broken_json.json.side_effect = KeyError("missing")
    return [
        pytest.param({"side_effect": requests.exceptions.Timeout("Timeout")}, id="timeout"),
        pytest.param({"side_effect": requests.exceptions.ConnectionError("No connection")}, id="connection-error"),
        pytest.param({"side_effect": requests.exceptions.RequestException("fail")}, id="request-exception"),
        pytest.param({"side_effect": RuntimeError("unexpected")}, id="unexpected-exception"),
        pytest.param({"return_value": bad_status}, id="rate-limited"),
        pytest.param({"return_value": empty}, id="empty-value"),
        pytest.param({"return_value": broken_json}, id="unreadable-body"),
    ]


class TestGetLatestGitHubRelease:
    """Test GitHub API interaction."""

    @patch("requests.get")
    def test_get_latest_github_release(self, mock_get):
        """Test fetching latest release from GitHub."""
        mock_response = MagicMock()
        mock_response.json.return_value = {"tag_name": "v2.1.0"}
        mock_response.raise_for_status = MagicMock()
        mock_get.return_value = mock_response

        version = get_latest_github_release()
        assert version == "v2.1.0"

    @pytest.mark.parametrize("answer", _failure_cases({"tag_name": ""}))
    def test_answers_none_when_the_lookup_fails(self, answer):
        with patch("requests.get", **answer):
            assert get_latest_github_release() is None

    @pytest.mark.parametrize("status", [404, 500])
    def test_answers_none_on_an_http_error_status(self, status):
        response = MagicMock()
        response.status_code = status
        response.raise_for_status.side_effect = _http_error(status)
        with patch("requests.get", return_value=response):
            assert get_latest_github_release() is None


class TestGetBranchHeadSha:
    """Test get_branch_head_sha function."""

    @patch("requests.get")
    def test_returns_sha_on_success(self, mock_get):
        from media_preview_generator.version_check import get_branch_head_sha

        mock_response = MagicMock()
        mock_response.json.return_value = {"commit": {"sha": "abc1234567890abcdef1234567890abcdef123456"}}
        mock_response.raise_for_status = MagicMock()
        mock_get.return_value = mock_response

        sha = get_branch_head_sha("dev")
        assert sha == "abc1234567890abcdef1234567890abcdef123456"

    @pytest.mark.parametrize("answer", _failure_cases({"commit": {"sha": ""}}))
    def test_returns_none_when_the_lookup_fails(self, answer):
        from media_preview_generator.version_check import get_branch_head_sha

        with patch("requests.get", **answer):
            assert get_branch_head_sha("dev") is None

    def test_returns_none_on_an_http_error_raised_by_the_call(self):
        from media_preview_generator.version_check import get_branch_head_sha

        with patch("requests.get", side_effect=_http_error(404)):
            assert get_branch_head_sha("dev") is None
