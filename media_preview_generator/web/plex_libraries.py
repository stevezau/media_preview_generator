"""The video libraries a Plex server lists over plain HTTP, and the one naming of a library's type for every server."""

import requests
import urllib3
from loguru import logger

from ..servers.base import PLEX_SECTION_KINDS
from ..servers.connection_messages import (
    NOT_PLEX_DATA,
    NotPlexDataError,
    plex_media_container,
    ssl_failed_message,
    timed_out_message,
    unreachable_message,
)
from ..utils import redact_secrets

_SPORTS_AGENT_PATTERNS = ("sportarr", "sportscanner")

# The Plex library types with videos to make previews for.
_VIDEO_SECTION_TYPES = tuple(PLEX_SECTION_KINDS)


def classify_library_type(section_type: str, agent: str) -> str:
    """Name a library's type the same way for every server.

    Args:
        section_type: Plex's section type or saved kind (``"movie"``, ``"show"``, ``"episode"``, ``"photo"``), or an
            Emby or Jellyfin collection type (``"movies"``, ``"tvshows"``, ``"homevideos"``, empty for mixed).
        agent: Plex metadata agent identifier, "" for other servers.

    Returns:
        ``"movie"``, ``"show"``, ``"sports"``, ``"other_videos"``, ``"photo"``, ``"home_videos"``,
        ``"music_videos"``, ``"mixed"``, or a type not listed here unchanged.
    """
    kind = (section_type or "").lower()
    agent_lower = (agent or "").lower()
    if kind in ("show", "episode", "tvshows"):
        return "sports" if any(pattern in agent_lower for pattern in _SPORTS_AGENT_PATTERNS) else "show"
    if kind in ("movie", "movies"):
        return "other_videos" if agent_lower == "com.plexapp.agents.none" else "movie"
    return {"homevideos": "home_videos", "musicvideos": "music_videos", "": "mixed"}.get(kind, kind)


def _fetch_libraries_via_http(
    plex_url: str,
    plex_token: str,
    verify_ssl: bool = True,
) -> list:
    """Fetch Plex libraries via direct HTTP request.

    Args:
        plex_url: Plex server URL
        plex_token: Plex authentication token
        verify_ssl: Whether to verify the server's TLS certificate

    Returns:
        List of library dicts with id, name, type, agent, and display_type.
    """
    if not verify_ssl:
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    response = requests.get(
        f"{plex_url.rstrip('/')}/library/sections",
        headers={"X-Plex-Token": plex_token, "Accept": "application/json"},
        timeout=10,
        verify=verify_ssl,
    )
    response.raise_for_status()

    libraries = []
    for section in plex_media_container(response).get("Directory", []):
        section_type = section.get("type")
        if section_type not in _VIDEO_SECTION_TYPES:
            continue
        agent = section.get("agent", "")
        libraries.append(
            {
                "id": str(section.get("key")),
                "name": section.get("title"),
                "type": section_type,
                "agent": agent,
                "display_type": classify_library_type(section_type, agent),
                "server_id": None,  # setup-wizard fast path: media_servers entry doesn't exist yet
                "server_name": None,
                "server_type": "plex",
            }
        )
    return libraries


def plex_libraries_or_error(
    plex_url: str, plex_token: str, *, verify_ssl: bool
) -> tuple[list[dict] | None, str | None, int]:
    """:func:`_fetch_libraries_via_http` with its failures turned into what a route answers.

    The order of the branches matters: a refused certificate (``SSLError``) and a connect timeout are both
    ``ConnectionError`` subclasses too.

    Returns:
        ``(libraries, None, 200)``, or ``(None, error_message, http_status)``.
    """
    try:
        return _fetch_libraries_via_http(plex_url, plex_token, verify_ssl=verify_ssl), None, 200
    except requests.exceptions.SSLError as e:
        error, status = ssl_failed_message(e), 502
        cause = f"the HTTPS connection failed ({e}). For a self-signed certificate, turn off 'Verify SSL certificate'"
    except requests.Timeout:
        error, status = timed_out_message("Plex", plex_url), 504
        cause = "it didn't answer in time. Try again in a minute"
    except requests.ConnectionError as e:
        error, status = unreachable_message("Plex", plex_url, e), 502
        cause = "it couldn't be reached. Check the URL and that Plex is running"
    except requests.HTTPError as e:
        code = e.response.status_code if e.response is not None else "unknown"
        if code == 401:
            error = "Plex rejected the authentication token. Re-authenticate with Plex or check your token."
        elif code == 403:
            error = "Access denied by Plex server. Ensure your account has access to this server."
        else:
            error = f"Plex returned HTTP {code}. Check Plex server logs for details."
        status, cause = 502, error
    except NotPlexDataError as e:
        error, status, cause = NOT_PLEX_DATA, 502, f"{NOT_PLEX_DATA} ({e})"
    except Exception as e:
        logger.opt(exception=True).debug("Plex libraries: request to {} failed", plex_url)
        error, status, cause = f"Couldn't load libraries: {redact_secrets(str(e))}", 500, f"{type(e).__name__}: {e}"
    logger.error("Plex libraries: couldn't load them from {}: {}.", plex_url, cause)
    return None, error, status
