"""Version helpers for the update badge: current version, SemVer parsing, and GitHub release / branch-head lookups."""

import re

import requests
from loguru import logger


def get_current_version() -> str:
    """Get the current version from package metadata.

    Priority order:
    1. Local _version.py (when running from source)
    2. Installed package metadata (when installed via pip)
    3. Fallback to "0.0.0"

    Returns:
        str: Current version string (e.g., "2.1.2")

    """
    try:
        from . import __version__

        return __version__
    except (ImportError, AttributeError):
        pass

    try:
        import importlib.metadata

        return importlib.metadata.version("media-preview-generator")
    except Exception:
        logger.debug("importlib.metadata version lookup failed", exc_info=True)

    logger.debug("Could not determine current version, using fallback")
    return "0.0.0"


def parse_version(version_str: str) -> tuple[int, int, int]:
    """Parse a semantic version string into comparable tuple.

    Args:
        version_str: Version string like "2.0.0", "1.5.3", "2.1.1.post14"

    Returns:
        Tuple of (major, minor, patch) integers

    Raises:
        ValueError: If version string format is invalid

    """
    # Remove any 'v' prefix and extract version parts
    clean_version = version_str.lstrip("v")

    # Match semantic version pattern (major.minor.patch) with optional suffixes
    # Supports: 2.0.0, v2.1.2, 2.1.1.post14, 2.3.1.dev5, 0.0.0+unknown, 2.3.1.dev5+g1234abc
    match = re.match(
        r"^(\d+)\.(\d+)\.(\d+)(?:\.(?:post|dev)\d+)?(?:-[a-zA-Z0-9.-]+)?(?:\+[a-zA-Z0-9.-]+)?$",
        clean_version,
    )

    if not match:
        raise ValueError(f"Invalid version format: {version_str}")

    major, minor, patch = match.groups()[:3]
    return (int(major), int(minor), int(patch))


_GITHUB_API = "https://api.github.com/repos/stevezau/media_preview_generator"


def _is_rate_limit(response: requests.Response) -> bool:
    # GitHub answers 403 as well as 429 at its rate limits, telling them apart from a refusal by these headers.
    if response.status_code == 429:
        return True
    headers = response.headers
    return response.status_code == 403 and (headers.get("x-ratelimit-remaining") == "0" or "retry-after" in headers)


def _github_json(path: str, what: str) -> dict | None:
    """GET one resource of this project's GitHub repository.

    Args:
        path: Path below the repository, e.g. "releases/latest".
        what: Name of the lookup, for the log.

    Returns:
        The answer's JSON object, or None if the lookup failed.

    """
    try:
        headers = {"User-Agent": "media-preview-generator-version-check"}
        response = requests.get(f"{_GITHUB_API}/{path}", headers=headers, timeout=3)
        response.raise_for_status()
        data = response.json()
    except requests.exceptions.Timeout:
        logger.debug("{} timed out - no internet connection or slow response", what)
        return None
    except requests.exceptions.ConnectionError:
        logger.debug("{} failed - no internet connection", what)
        return None
    except requests.exceptions.HTTPError as e:
        status = e.response.status_code if e.response is not None else None
        if e.response is not None and _is_rate_limit(e.response):
            logger.debug("{} failed: GitHub API rate limit exceeded", what)
        elif status == 404:
            logger.debug("{} failed: not found on GitHub", what)
        else:
            logger.debug("{} failed: GitHub API error {}", what, status)
        return None
    except requests.exceptions.RequestException as e:
        logger.debug("{} request failed: {}", what, e)
        return None
    except ValueError as e:
        logger.debug("{} got an invalid response from GitHub: {}", what, e)
        return None
    except Exception:
        logger.warning(
            "{} against GitHub failed unexpectedly. "
            "The dashboard's 'New release available' badge will be silent until the next check succeeds.",
            what,
            exc_info=True,
        )
        return None
    if not isinstance(data, dict):
        logger.debug("{} got an invalid response from GitHub: not a JSON object", what)
        return None
    return data


def get_latest_github_release() -> str | None:
    """Query GitHub API for the latest release version.

    Returns:
        str: Latest release version string, or None if failed

    """
    data = _github_json("releases/latest", "Update check")
    if data is None:
        return None
    latest_version = data.get("tag_name")
    if not latest_version:
        logger.debug("GitHub API returned empty tag_name")
        return None
    return latest_version


def get_branch_head_sha(branch: str) -> str | None:
    """Query GitHub API for the latest commit SHA on a branch.

    Args:
        branch: Branch name (e.g., "dev")

    Returns:
        str: Full 40-char SHA of branch head, or None if failed

    """
    data = _github_json(f"branches/{branch}", "Branch head check")
    if data is None:
        return None
    commit = data.get("commit")
    sha = commit.get("sha") if isinstance(commit, dict) else None
    if not sha:
        logger.debug("GitHub API returned empty branch sha")
        return None
    return sha
