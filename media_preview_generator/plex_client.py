"""Plex Media Server client and API interactions.

Handles Plex server connection, XML parsing monkey patch for debugging,
and library querying.
"""

import os
import threading
import time
import xml.etree.ElementTree
from collections.abc import Callable, MutableMapping
from typing import TYPE_CHECKING

import requests
import urllib3
from loguru import logger
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .config import (
    Config,
    expand_path_mapping_candidates,
)

if TYPE_CHECKING:
    from requests.sessions import _Settings  # only in the type stubs

# Plex URLs already warned about in this process: the warning is for a choice the user made, so once per start.
_unchecked_certificate_warned: set[str] = set()

# One outage logs one error line: every job and every retry reaches Plex through plex_server(), so a Plex that is
# down would otherwise log the same error once per call (thousands of lines). Tracked per server address: one server
# being down says nothing about another.
_outage_lock = threading.Lock()
_unreachable_plex_urls: set[str] = set()


def _note_plex_unreachable(plex_url: str) -> bool:
    """Record a failed connection to ``plex_url``; True for the first failure of its outage."""
    with _outage_lock:
        first = plex_url not in _unreachable_plex_urls
        _unreachable_plex_urls.add(plex_url)
        return first


def _note_plex_reachable(plex_url: str) -> bool:
    """Record a successful connection to ``plex_url``; True when it ends its outage."""
    with _outage_lock:
        recovered = plex_url in _unreachable_plex_urls
        _unreachable_plex_urls.discard(plex_url)
        return recovered


class _PlexSession(requests.Session):
    """A session whose ``verify = False`` holds even when ``REQUESTS_CA_BUNDLE`` is set.

    requests swaps a session's ``verify = False`` for the environment's bundle path whenever the request
    itself doesn't pass ``verify`` (psf/requests#3829), and plexapi never does, so Verify SSL off would
    still check Plex's certificate.
    """

    def merge_environment_settings(
        self,
        url: str | bytes | None,
        proxies: MutableMapping[str, str] | None,
        stream: bool | None,
        verify: bool | str | None,
        cert: str | tuple[str, str] | None,
    ) -> "_Settings":
        """Merge request and environment settings, keeping the session's ``verify = False``."""
        settings = super().merge_environment_settings(url, proxies, stream, verify, cert)
        if self.verify is False and verify is None:
            settings["verify"] = False
        return settings


def _log_prefix(config: Config) -> str:
    """Return the per-server log prefix for a Config view, or empty string.

    When ``Config.server_display_name`` is set (i.e. the Config was
    derived from a specific media_servers entry), every Plex log line prepends
    ``[<name>] `` so multi-server installs get clear attribution. When unset
    (setup wizard / legacy global view), returns ``""`` and the wording stays
    backward-compatible.
    """
    name = getattr(config, "server_display_name", None)
    return f"[{name}] " if name else ""


def _plex_item_id(m) -> str:
    """Return Plex's bare ``ratingKey`` for ``m`` (e.g. ``"54321"``).

    Why: PlexAPI's ``m.key`` is the URL ``/library/metadata/<id>`` — passing it
    downstream as ``item_id`` doubles the prefix when ``PlexBundleAdapter`` builds
    ``/library/metadata/{item_id}/tree``, which silently 404s and reports
    ``skipped_not_indexed`` for every item.
    """
    raw = getattr(m, "ratingKey", None)
    if isinstance(raw, str | int) and str(raw).strip():
        return str(raw)
    key = str(getattr(m, "key", "") or "")
    return key.rsplit("/", 1)[-1] if key else key


def retry_plex_call(func, *args, max_retries=3, retry_delay=1.0, **kwargs):
    """Retry a Plex API call if it fails due to XML parsing errors.

    This handles cases where Plex returns incomplete XML due to being busy.

    Args:
        func: Function to call
        *args: Positional arguments for the function
        max_retries: Maximum number of retries (default: 3)
        retry_delay: Delay between retries in seconds (default: 1.0)
        **kwargs: Keyword arguments for the function

    Returns:
        Result of the function call

    Raises:
        Exception: If all retries fail

    """
    last_exception = None

    for attempt in range(max_retries + 1):
        try:
            return func(*args, **kwargs)
        except xml.etree.ElementTree.ParseError as e:
            last_exception = e
            if attempt < max_retries:
                logger.warning(
                    "Plex gave an unreadable reply (try {} of {}). Trying again in {:.1f}s.",
                    attempt + 1,
                    max_retries + 1,
                    retry_delay,
                )
                time.sleep(retry_delay)
                retry_delay *= 1.5  # Exponential backoff
            else:
                logger.error(
                    "Plex kept giving unreadable replies after {} tries, so this call was dropped. "
                    "Plex may be overloaded or restarting. Wait a minute and try again. If it keeps happening, "
                    "restart Plex Media Server. Other work continues; only this call failed.",
                    max_retries + 1,
                )
        except (
            ConnectionError,
            TimeoutError,
            requests.exceptions.ConnectionError,
            requests.exceptions.Timeout,
            requests.exceptions.ReadTimeout,
        ) as e:
            last_exception = e
            if attempt < max_retries:
                logger.warning(
                    "Couldn't reach Plex (try {} of {}): {}. Trying again in {:.1f}s.",
                    attempt + 1,
                    max_retries + 1,
                    e,
                    retry_delay,
                )
                time.sleep(retry_delay)
                retry_delay *= 1.5
            else:
                logger.error(
                    "Couldn't reach Plex after {} tries: {}. Check that Plex is running and that the URL and "
                    "token on the server's Connection tab are right. This job stops; other jobs go on.",
                    max_retries + 1,
                    e,
                )
        except Exception:
            # For other errors, don't retry
            raise

    # If we get here, all retries failed
    raise last_exception


def plex_server(config: Config):
    """Create Plex server connection with retry strategy and XML debugging.

    Args:
        config: Configuration object

    Returns:
        PlexServer: Configured Plex server instance

    Raises:
        ConnectionError: If unable to connect to Plex server
        requests.exceptions.RequestException: If connection fails after retries

    """
    # Plex Interface with retry strategy
    retry_strategy = Retry(
        total=3,
        backoff_factor=0.3,
        status_forcelist=[500, 502, 503, 504],
    )
    adapter = HTTPAdapter(max_retries=retry_strategy)
    session = _PlexSession()

    verify_ssl = config.plex_verify_ssl
    session.verify = verify_ssl
    if not verify_ssl:
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        if config.plex_url not in _unchecked_certificate_warned:
            _unchecked_certificate_warned.add(config.plex_url)
            logger.warning(
                "{}Plex's HTTPS certificate isn't checked: Verify SSL certificate is off on the server's "
                "Connection tab.",
                _log_prefix(config),
            )
    session.mount("http://", adapter)
    session.mount("https://", adapter)

    # Create Plex server instance with proper error handling
    from plexapi.server import PlexServer

    try:
        # The address stays out of these progress lines, which a user reads and shares; a failure names it.
        logger.info("{}Connecting to Plex...", _log_prefix(config))
        logger.debug("{}Plex address: {}", _log_prefix(config), config.plex_url)
        plex = PlexServer(
            config.plex_url,
            config.plex_token,
            timeout=config.plex_timeout,
            session=session,
        )
        logger.info("{}Successfully connected to Plex", _log_prefix(config))
        if _note_plex_reachable(config.plex_url):
            logger.info("Plex is reachable again")
        return plex
    except requests.exceptions.SSLError as e:
        from .servers.connection_messages import ssl_failed_message

        logger.error(
            "Couldn't connect to Plex at {}. {} This job stops; other jobs go on.",
            config.plex_url,
            ssl_failed_message(e),
        )
        raise ConnectionError(f"Unable to connect to Plex server at {config.plex_url}: {e}") from e
    except (
        requests.exceptions.ConnectionError,
        requests.exceptions.ConnectTimeout,
        requests.exceptions.ReadTimeout,
        requests.exceptions.RequestException,
    ) as e:
        if _note_plex_unreachable(config.plex_url):
            logger.error(
                "Can't reach Plex at {} ({}). Check that Plex is running and that the URL on the server's "
                "Connection tab is right (include http:// or https:// and the port, usually 32400). "
                "This job stops; other jobs go on. Further failures are logged at debug level until Plex answers.",
                config.plex_url,
                e,
            )
        else:
            logger.debug("Can't reach Plex at {} ({}); Plex is still unreachable.", config.plex_url, e)
        raise ConnectionError(f"Unable to connect to Plex server at {config.plex_url}: {e}") from e


def _build_episode_title(item) -> str:
    """Build display title for episode media items."""
    show_title = getattr(item, "grandparentTitle", "") or getattr(item, "title", "Unknown")
    season_episode = str(getattr(item, "seasonEpisode", "")).upper()
    return f"{show_title} {season_episode}".strip()


def _extract_item_locations(item) -> list[str]:
    """Extract non-empty locations from a Plex item."""
    locations = getattr(item, "locations", None) or []
    return [str(location).strip() for location in locations if str(location).strip()]


def _mismatch_covered_by_mappings(
    webhook_pfx: str,
    plex_pfx: str,
    path_mappings: list[dict],
) -> bool:
    """Check whether a detected prefix mismatch is already handled by a configured mapping.

    A mismatch is considered covered when any mapping row maps between the
    Plex prefix (or its children) and the webhook prefix (via plex_prefix,
    local_prefix, or webhook_prefixes).

    Args:
        webhook_pfx: Webhook-side prefix detected from the unmatched webhook path.
        plex_pfx: Plex-side prefix detected from the unmatched webhook path.
        path_mappings: List from normalize_path_mappings().

    Returns:
        True if an existing mapping already covers this prefix pair.

    """
    if not path_mappings:
        return False
    wp = webhook_pfx.rstrip("/").lower()
    pp = plex_pfx.rstrip("/").lower()
    for row in path_mappings:
        # Accept either ``remote_prefix`` (the canonical multi-vendor key)
        # or the legacy ``plex_prefix`` alias so dedup correctly skips rows
        # written via the modern API.
        row_plex = (row.get("remote_prefix") or row.get("plex_prefix") or "").strip().rstrip("/").lower()
        row_local = (row.get("local_prefix") or "").strip().rstrip("/").lower()
        row_webhooks = [
            w.strip().rstrip("/").lower() for w in (row.get("webhook_prefixes") or []) if w and str(w).strip()
        ]
        plex_side = {row_plex, row_local}
        webhook_side = set(row_webhooks) | plex_side
        if pp in plex_side and wp in webhook_side:
            return True
    return False


def _resolve_item_media_type(section_type: str) -> str | None:
    """Map Plex section metadata type to internal media type."""
    if section_type == "movie":
        return "movie"
    if section_type in ("episode", "photo"):
        return section_type
    return None


# A webhook burst (a season pack: one job per file, each nudging on arrival, on every retry and after publishing) would
# otherwise ask Plex to scan the same series folder hundreds of times an hour. Process-wide: server objects are rebuilt
# per job. Keyed by (server URL, section, folder); the value is when the request that started the window was sent.
_PARTIAL_SCAN_COOLDOWN_S = 60.0
_partial_scan_lock = threading.Lock()
_partial_scan_sent_at: dict[tuple[str, str, str], float] = {}
_monotonic = time.monotonic


def _claim_partial_scan(key: tuple[str, str, str]) -> float | None:
    """Take the one scan request ``key`` gets per cooldown window.

    Returns:
        When the claim was taken (what :func:`_release_partial_scan` gives back); None when a request was sent (or is
        being sent) in the window.
    """
    now = _monotonic()
    with _partial_scan_lock:
        for stale in [k for k, sent in _partial_scan_sent_at.items() if now - sent >= _PARTIAL_SCAN_COOLDOWN_S]:
            del _partial_scan_sent_at[stale]
        if key in _partial_scan_sent_at:
            return None
        _partial_scan_sent_at[key] = now
        return now


def _release_partial_scan(key: tuple[str, str, str], claimed_at: float) -> None:
    """Give back a claim whose request failed, so the next caller sends one.

    Only the caller's own: a request that fails after its window has passed must not take a newer request's claim.
    """
    with _partial_scan_lock:
        if _partial_scan_sent_at.get(key) == claimed_at:
            del _partial_scan_sent_at[key]


def trigger_plex_partial_scan(
    plex_url: str,
    plex_token: str,
    unresolved_paths: list[str],
    path_mappings: list[dict] | None = None,
    verify_ssl: bool = True,
    server_display_name: str | None = None,
) -> list[str]:
    """Trigger targeted Plex library scans for unresolved webhook paths.

    When webhook paths cannot be resolved to Plex items (because Plex hasn't
    scanned the file yet), this function determines the correct library section
    and parent folder for each unresolved path and issues a partial scan via
    ``GET /library/sections/{id}/refresh?path={folder}``.

    This is much faster than a full library scan and allows the subsequent
    retry attempt to find the item in Plex's database.

    At most one scan request is sent per (server, section, folder) per
    ``_PARTIAL_SCAN_COOLDOWN_S``, across every caller in the process; a
    request that fails doesn't count. A path whose folder was requested
    inside that window is reported as triggered without a new request.
    That includes a caller arriving while the first request is still in
    flight: it reports the folder as triggered even if that request then
    fails. The failed request frees the folder, so the next attempt for
    it sends a new request.

    Args:
        plex_url: Plex server URL (e.g. ``http://localhost:32400``).
        plex_token: Plex authentication token.
        unresolved_paths: File paths that could not be resolved to Plex items.
        path_mappings: Optional path mapping configuration for expanding
            webhook paths into Plex-native equivalents.
        verify_ssl: Whether to verify TLS certificates for Plex connections.

    Returns:
        List of paths for which a scan was successfully triggered, now or
        inside the cooldown window.

    """
    if not unresolved_paths:
        return []

    # Per-server prefix for log lines below; empty when called without
    # a name (e.g. setup wizard).
    log_prefix = f"[{server_display_name}] " if server_display_name else ""

    if not verify_ssl:
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    scanned: list[str] = []
    requests_sent = 0

    try:
        resp = requests.get(
            f"{plex_url.rstrip('/')}/library/sections",
            headers={"X-Plex-Token": plex_token, "Accept": "application/json"},
            timeout=10,
            verify=verify_ssl,
        )
        resp.raise_for_status()
        sections = resp.json().get("MediaContainer", {}).get("Directory", [])
    except requests.RequestException as e:
        logger.warning(
            "Couldn't ask Plex for its library list to start a targeted scan: {}. "
            "The preview files were saved. Plex finds them at its next scheduled scan, or when you scan manually.",
            e,
        )
        return []

    # Build lookup: normalised location prefix -> (section_key, raw_location, section_title)
    # sorted longest-first so more-specific mounts match before broader ones.
    # Also capture the section title so we can render "section 2 (TV Shows)"
    # in scan-trigger logs — integer alone is opaque to humans.
    section_locations: list[tuple[str, str, str]] = []
    section_titles: dict[str, str] = {}
    for section in sections:
        section_key = str(section.get("key", ""))
        section_title = str(section.get("title", ""))
        if section_key and section_title:
            section_titles[section_key] = section_title
        for loc in section.get("Location", []):
            loc_path = loc.get("path", "")
            if loc_path:
                norm = loc_path.rstrip("/") + "/"
                section_locations.append((norm, section_key, loc_path))
    section_locations.sort(key=lambda t: len(t[0]), reverse=True)

    for unresolved in unresolved_paths:
        candidates = expand_path_mapping_candidates(unresolved, path_mappings) if path_mappings else [unresolved]
        scan_targets: set[tuple[str, str]] = set()

        for candidate in candidates:
            norm_candidate = candidate.rstrip("/") + "/"
            for loc_prefix, section_key, _raw_loc in section_locations:
                if not norm_candidate.startswith(loc_prefix):
                    continue

                # Use the top-level subfolder (series or movie folder).
                rel = candidate[len(loc_prefix.rstrip("/")) :]
                parts = [p for p in rel.split("/") if p]
                scan_folder = loc_prefix.rstrip("/") + "/" + parts[0] if len(parts) >= 2 else loc_prefix.rstrip("/")
                scan_targets.add((section_key, scan_folder))
                break  # First prefix match is best (sorted longest-first)

        if not scan_targets:
            logger.debug("No matching Plex library section found for unresolved path: {}", unresolved)
            continue

        triggered = False
        for section_key, scan_folder in sorted(scan_targets):
            throttle_key = (plex_url.rstrip("/"), section_key, scan_folder)
            claimed_at = _claim_partial_scan(throttle_key)
            if claimed_at is None:
                logger.debug(
                    "{}Partial scan suppressed for section {}: {} (requested less than {:.0f}s ago)",
                    log_prefix,
                    section_key,
                    scan_folder,
                    _PARTIAL_SCAN_COOLDOWN_S,
                )
                triggered = True
                continue
            sent = False
            try:
                scan_resp = requests.get(
                    f"{plex_url.rstrip('/')}/library/sections/{section_key}/refresh",
                    params={"path": scan_folder},
                    headers={"X-Plex-Token": plex_token},
                    timeout=10,
                    verify=verify_ssl,
                )
                if scan_resp.status_code == 200:
                    sent = True
                    requests_sent += 1
                    section_title = section_titles.get(section_key, "")
                    section_label = f'{section_key} ("{section_title}")' if section_title else section_key
                    logger.info(
                        "{}Triggered partial scan for section {}: {}",
                        log_prefix,
                        section_label,
                        scan_folder,
                    )
                    triggered = True
                else:
                    logger.warning(
                        "Plex refused to start a targeted scan (HTTP {}) for library section {} at {!r}. "
                        "The preview files were saved. Plex finds them at its next scheduled scan. "
                        "If this keeps happening, check that the token on the server's Connection tab "
                        "still has admin permissions.",
                        scan_resp.status_code,
                        section_key,
                        scan_folder,
                    )
            except requests.RequestException as e:
                logger.warning(
                    "Couldn't ask Plex to scan the folder {!r}: {}. The preview file was saved. "
                    "Plex finds it at its next scheduled scan, or when you scan manually.",
                    scan_folder,
                    e,
                )
            finally:
                if not sent:
                    _release_partial_scan(throttle_key, claimed_at)

        if triggered:
            scanned.append(unresolved)
        else:
            logger.debug("Matching Plex sections found but partial scans did not succeed for: {}", unresolved)

    if requests_sent:
        logger.info(
            "{}Triggered partial scans for {}/{} unresolved path(s)",
            log_prefix,
            len(scanned),
            len(unresolved_paths),
        )

    return scanned


VIDEO_EXTENSIONS = frozenset({".mkv", ".mp4", ".avi", ".m4v", ".ts", ".wmv", ".mov", ".flv", ".webm"})


def _expand_directory_to_media_files(
    paths: list[str],
    path_mappings: list[dict] | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> list[str]:
    """Expand directory paths into contained media files; pass file paths through unchanged.

    When a user submits a directory (e.g. a TV series root folder) via the
    manual trigger or webhook, this walks the directory tree and returns all
    video files found within it.  Non-directory paths are returned as-is so
    existing file-path behaviour is preserved.

    Path mappings are applied before the directory check so that a webhook-style
    path (e.g. ``/data/TV Shows/...``) can resolve to a local directory even
    when the local mount point differs (e.g. ``/disk/TV Shows/...``).

    Args:
        paths: Absolute paths that may be files or directories.
        path_mappings: Optional path-mapping rows from config for resolving
            webhook/Plex paths to local equivalents.
        cancel_check: True once the job is cancelled; the walk stops at the next folder (a big library takes minutes).

    Returns:
        Flat list of file paths with directories replaced by their media files; what was found so far when cancelled.
    """
    expanded: list[str] = []
    for path in paths:
        if cancel_check and cancel_check():
            return expanded
        if not isinstance(path, str):
            expanded.append(path)
            continue

        candidates = expand_path_mapping_candidates(path, path_mappings) if path_mappings else [path]
        resolved_dir = None
        for candidate in candidates:
            if os.path.isdir(candidate):
                resolved_dir = candidate
                break

        if resolved_dir is not None:
            found: list[str] = []
            for root, _, files in os.walk(resolved_dir, followlinks=True):
                if cancel_check and cancel_check():
                    return expanded
                found.extend(os.path.join(root, f) for f in files if os.path.splitext(f)[1].lower() in VIDEO_EXTENSIONS)
            media_files = sorted(found)
            if media_files:
                if resolved_dir != path:
                    logger.info("Mapped directory '{}' -> '{}'", path, resolved_dir)
                logger.info("Expanded directory '{}' into {} media file(s)", resolved_dir, len(media_files))
                expanded.extend(media_files)
            else:
                logger.warning(
                    "No video files in folder {!r} (looked for .mkv, .mp4, .avi, .m4v, .ts, .wmv, .mov, .flv, "
                    ".webm). Skipped. If you expected videos here, check the file extensions and folder permissions.",
                    resolved_dir,
                )
                expanded.append(path)
        else:
            expanded.append(path)
    return expanded
