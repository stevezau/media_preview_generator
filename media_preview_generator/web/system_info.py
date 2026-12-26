"""What this install is running: its version and update state, and whether its time zone is set."""

import os
import threading
import time

from loguru import logger


def get_timezone_info() -> dict:
    """Detect container timezone configuration.

    Returns a dict with the current timezone name and whether the TZ env var
    is set.  Includes a ``warning`` key when the container appears to be using
    the default UTC timezone without an explicit TZ variable — a common Docker
    misconfiguration that causes schedules and timestamps to be wrong.
    """
    tz_env = os.environ.get("TZ", "")
    system_tz = time.tzname[0]

    # No explicit TZ *and* system reports UTC → likely misconfigured container
    needs_warning = not tz_env and system_tz == "UTC"

    result: dict = {"timezone": system_tz, "tz_env_set": bool(tz_env)}
    if needs_warning:
        # HTML — the dashboard injects this into an alert via innerHTML
        # and the help lines need proper breaks to be readable.  The
        # Settings page has its own static markup for the same message.
        result["warning"] = (
            "Your container timezone is UTC (default). "
            "Scheduled jobs and log timestamps may not match your local time."
            "<br><br>"
            '<span class="small">To fix, either:</span>'
            '<ul class="small mb-0 mt-1">'
            "<li>Add <code>-v /etc/localtime:/etc/localtime:ro</code> to your "
            "Docker run command <em>(recommended)</em></li>"
            "<li>Or set <code>-e TZ=America/New_York</code> "
            "(replace with your timezone)</li>"
            "</ul>"
        )
    return result


version_cache: dict = {"result": None, "fetched_at": 0.0}
version_cache_lock = threading.Lock()
_VERSION_CACHE_TTL = 3600  # seconds


def _installed_build() -> dict:
    """Identify the running build from env vars and package metadata alone (no network).

    Returns:
        Dict with current_version and install_type, plus the GIT_BRANCH / GIT_SHA they came
        from (empty when unset or left at the Dockerfile's "unknown" default).
    """
    from ..utils import is_docker_environment
    from ..version_check import get_current_version, parse_version

    git_branch_raw = (os.environ.get("GIT_BRANCH") or "").strip()
    git_sha_raw = (os.environ.get("GIT_SHA") or "").strip()

    # Dockerfile ARG defaults are the literal string "unknown".
    is_local_docker = git_branch_raw == "unknown" and git_sha_raw == "unknown"
    git_branch = "" if git_branch_raw == "unknown" else git_branch_raw
    git_sha = "" if git_sha_raw == "unknown" else git_sha_raw

    if is_local_docker:
        # Local Docker build (Dockerfile defaults, not CI)
        install_type, current_version = "local_docker", "local build"
    elif git_branch.lower().startswith("pr-") and git_sha:
        install_type, current_version = "pr_build", f"PR-{git_branch.split('-', 1)[1]}"
    elif git_branch and git_sha:
        # CI Docker build: a version tag (e.g. 3.4.1) is a release image, any other branch a dev image.
        try:
            parse_version(git_branch)
            install_type, current_version = "docker", git_branch.lstrip("v")
        except ValueError:
            install_type, current_version = "dev_docker", f"{git_branch}@{git_sha[:7]}"
    else:
        # Non-Docker: source checkout or pip install
        install_type = "source" if not is_docker_environment() else "docker"
        current_version = get_current_version()

    return {
        "current_version": current_version,
        "install_type": install_type,
        "git_branch": git_branch,
        "git_sha": git_sha,
    }


def read_version_info() -> dict:
    """Build version info, using a 1-hour TTL cache for the GitHub API call.

    The installed version and install_type are cheap to compute and never
    change at runtime, but the latest-release lookup hits the GitHub API,
    so we cache the full result for ``_VERSION_CACHE_TTL`` seconds.

    Returns:
        Dict with current_version, latest_version, update_available,
        and install_type.
    """
    with version_cache_lock:
        if (
            version_cache["result"] is not None
            and (time.monotonic() - version_cache["fetched_at"]) < _VERSION_CACHE_TTL
        ):
            return version_cache["result"]

    from ..version_check import get_branch_head_sha, get_latest_github_release, parse_version

    build = _installed_build()
    install_type = build["install_type"]
    current_version = build["current_version"]
    update_available = False

    if install_type in ("local_docker", "pr_build"):
        # Reference the latest release only: these builds never show the update banner.
        latest_version = get_latest_github_release()
    elif install_type == "dev_docker":
        head_sha = get_branch_head_sha(build["git_branch"])
        if head_sha and not head_sha.startswith(build["git_sha"]):
            update_available = True
        latest_version = f"{build['git_branch']}@{head_sha[:7]}" if head_sha else None
    else:
        latest_version = get_latest_github_release()
        if latest_version:
            try:
                update_available = parse_version(latest_version) > parse_version(current_version)
            except ValueError:
                logger.debug("Could not compare versions for update check")

    result = {
        "current_version": current_version,
        "latest_version": latest_version,
        "update_available": update_available,
        "install_type": install_type,
    }

    with version_cache_lock:
        version_cache["result"] = result
        version_cache["fetched_at"] = time.monotonic()

    return result


def present_version(info: dict) -> dict:
    """A version check with the words every screen shows: the version's ``label`` and the update ``state``.

    Args:
        info: ``current_version``, ``install_type``, ``latest_version`` and ``update_available``.

    Returns:
        ``info`` plus ``label`` (``v3.4.1``, ``dev@a9c8177``, ``PR-12``, ``local build``) and ``state``
        (``update``, ``current``, ``unreleased`` or ``unknown``).
    """
    current = info["current_version"] or "unknown"
    if info["install_type"] in ("local_docker", "pr_build"):
        state = "unreleased"
    elif info["update_available"]:
        state = "update"
    elif info["latest_version"]:
        state = "current"
    else:
        state = "unknown"
    return {**info, "label": f"v{current}" if current[:1].isdigit() else current, "state": state}


def navbar_version_info() -> dict:
    """The version every page's navbar shows, built without waiting on GitHub.

    Reads the last cached check whatever its age: it only flags a newer release, and the
    startup pre-warm, the Dashboard and Settings refresh it. Until the first check lands it
    falls back to the installed version with no update flag.

    Returns:
        Dict with label, update_available, and latest_version.
    """
    with version_cache_lock:
        cached = version_cache["result"]
    info = cached or {**_installed_build(), "latest_version": None, "update_available": False}
    return {
        "label": present_version(info)["label"],
        "update_available": bool(info["update_available"]),
        "latest_version": info["latest_version"],
    }
