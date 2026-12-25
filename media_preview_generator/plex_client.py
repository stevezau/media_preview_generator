"""The connection to a Plex server and its retries, folder scan requests, and turning folders into media files."""

import itertools
import os
import threading
import time
import xml.etree.ElementTree
from collections.abc import Callable
from typing import Any

import requests
import urllib3
from loguru import logger
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from . import utils
from .config import (
    Config,
    expand_path_mapping_candidates,
)

# Plex URLs already warned about in this process: the warning is for a choice the user made, so once per start.
_unchecked_certificate_warned: set[str] = set()

# One outage logs one error line for each cause (Plex doesn't answer, its certificate is refused). Every job and every
# call reaches Plex through a _PlexSession, so a Plex that is down would otherwise log the same error once per call
# (thousands of lines). Tracked per server address: one server being down says nothing about another.
_outage_lock = threading.Lock()
_plex_outages: dict[str, set[str]] = {}


def _note_plex_unreachable(plex_url: str, cause: str) -> bool:
    """Record a failure to reach ``plex_url``; True for the first one of its outage with this cause."""
    with _outage_lock:
        causes = _plex_outages.setdefault(plex_url, set())
        first = cause not in causes
        causes.add(cause)
        return first


def _note_plex_reachable(plex_url: str) -> bool:
    """Record an answer from ``plex_url``; True when it ends its outage."""
    with _outage_lock:
        return _plex_outages.pop(plex_url, None) is not None


class _PlexCall(threading.local):
    """The :func:`retry_plex_call` this thread is in.

    Attributes:
        running: A session sends each request once, because the call around it does the retrying.
        session: The last session that sent a request in it, so a failure is logged with that server's name.
    """

    running = False
    session: "_PlexSession | None" = None


_plex_call = _PlexCall()

# Requests that change nothing in Plex, so sending one again is safe. Analyze is a PUT, and Plex answers it only once it
# is done: resending one that timed out would run it again.
_READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

# Three retries, each wait 1.5 times the last. A call wrapped in retry_plex_call rides out about 12 s of a restarting
# Plex. A read nobody wrapped, such as the first connection, gets about 2 s: a web page is often waiting for it.
_MAX_RETRIES = 3
_RETRY_DELAY_S = 2.5
_UNWRAPPED_READ_RETRY_DELAY_S = 0.4
# How often a wait for the next try looks for a cancel.
_CANCEL_POLL_S = 0.5


class _PlexSession(requests.Session):
    """One Plex server's session: it sends reads through :func:`retry_plex_call` and notices when Plex is back.

    Its ``verify = False`` holds even when ``REQUESTS_CA_BUNDLE`` is set. requests swaps a session's
    ``verify = False`` for the environment's bundle path whenever the request itself doesn't pass ``verify``
    (psf/requests#3829), and plexapi never does, so Verify SSL off would still check Plex's certificate.
    """

    def __init__(self, plex_url: str, log_prefix: str) -> None:
        super().__init__()
        self.plex_url = plex_url
        self.log_prefix = log_prefix
        # Only the replies of a Plex that is still starting (5xx) are retried here. A request that got no reply is
        # retry_plex_call's: two layers would multiply, and a hung Plex would hold one call for 16 timeouts.
        # connect and other are 0 rather than False: requests only recognises the error urllib3 raises for a spent
        # retry. read is False because a read timeout is already the error requests expects.
        adapter = HTTPAdapter(
            max_retries=Retry(
                total=3,
                connect=0,
                read=False,
                other=0,
                backoff_factor=0.3,
                status_forcelist=[500, 502, 503, 504],
                allowed_methods=_READ_METHODS,
            )
        )
        self.mount("http://", adapter)
        self.mount("https://", adapter)

    def request(self, method: str, url: str | bytes, *args: Any, **kwargs: Any) -> requests.Response:
        """Send a request: once inside :func:`retry_plex_call`, else a read gets a short retry of its own."""
        if not _plex_call.running and method.upper() in _READ_METHODS:
            return retry_plex_call(
                self.request, method, url, *args, retry_delay=_UNWRAPPED_READ_RETRY_DELAY_S, **kwargs
            )
        _plex_call.session = self
        response = super().request(method, url, *args, **kwargs)
        # A 5xx comes from a Plex that is starting or overloaded, or from a proxy in front of one that is down.
        if response.status_code < 500 and _note_plex_reachable(self.plex_url):
            logger.info("{}Plex is reachable again", self.log_prefix)
        return response

    def merge_environment_settings(
        self,
        url: str,
        proxies: dict[str, str] | None,
        stream: bool | None,
        verify: bool | str | None,
        cert: str | tuple[str, str] | None,
    ) -> dict[str, Any]:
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


# requests' own ConnectionError and Timeout are not Python's.
_NO_REPLY_ERRORS = (
    ConnectionError,
    TimeoutError,
    requests.exceptions.ConnectionError,
    requests.exceptions.Timeout,
)


def retry_plex_call(
    func: Callable[..., Any],
    *args: Any,
    max_retries: int = _MAX_RETRIES,
    retry_delay: float = _RETRY_DELAY_S,
    cancel_check: Callable[[], bool] | None = None,
    **kwargs: Any,
) -> Any:
    """Call Plex, and try again when it gives no reply or one that is cut short, as a busy Plex does.

    This is the only retry for those: a request sent inside it goes out once per try, so ``max_retries=0`` is one
    request and one timeout. For reads only, since the call may be sent again.

    Args:
        func: Function to call.
        *args: Positional arguments for the function.
        max_retries: How many more times to try after the first.
        retry_delay: Seconds before the second try; each later wait is 1.5 times the last.
        cancel_check: True once the job is cancelled; the wait for the next try then ends and the last error is raised.
        **kwargs: Keyword arguments for the function.

    Returns:
        Result of the function call.

    Raises:
        Exception: What the last try raised, or at once any error that isn't a missing or unreadable reply.
    """
    before = _plex_call.running, _plex_call.session
    _plex_call.running, _plex_call.session = True, None
    try:
        for attempt in itertools.count(1):
            try:
                return func(*args, **kwargs)
            except (xml.etree.ElementTree.ParseError, *_NO_REPLY_ERRORS) as exc:
                if attempt > max_retries:
                    _log_plex_failure(_plex_call.session, exc)
                    raise
                _log_plex_retry(_plex_call.session, exc, attempt, max_retries + 1, retry_delay)
                if not _wait_for_next_try(retry_delay, cancel_check):
                    raise
                retry_delay *= 1.5
    finally:
        _plex_call.running, _plex_call.session = before


def _wait_for_next_try(seconds: float, cancel_check: Callable[[], bool] | None) -> bool:
    """Wait ``seconds``; False as soon as ``cancel_check`` says the job was cancelled."""
    if cancel_check is None:
        time.sleep(seconds)
        return True
    while not cancel_check():
        if seconds <= 0:
            return True
        time.sleep(min(seconds, _CANCEL_POLL_S))
        seconds -= _CANCEL_POLL_S
    return False


def _log_plex_retry(session: _PlexSession | None, error: Exception, attempt: int, tries: int, delay: float) -> None:
    """Say that a call is tried again: a warning for a wait a person would notice, unless the outage is logged."""
    outage_logged = session is not None and session.plex_url in _plex_outages
    unreadable = isinstance(error, xml.etree.ElementTree.ParseError)
    logger.log(
        "WARNING" if delay >= 1 and not outage_logged else "DEBUG",
        "{}{} (try {} of {}): {}. Trying again in {:.1f}s.",
        session.log_prefix if session else "",
        "Plex gave an unreadable reply" if unreadable else "Couldn't reach Plex",
        attempt,
        tries,
        error,
        delay,
    )


def _log_plex_failure(session: _PlexSession | None, error: Exception) -> None:
    """Say why a call to Plex failed and what to check: one error per outage and cause, debug lines after that.

    What the failure means for the work at hand is the caller's to say: this runs for jobs that go on, for jobs that
    stop and for web pages.
    """
    prefix = session.log_prefix if session else ""
    if isinstance(error, xml.etree.ElementTree.ParseError):
        logger.error(
            "{}Plex keeps giving replies that can't be read ({}). It may be overloaded or restarting. Wait a minute "
            "and try again. If it keeps happening, restart Plex Media Server.",
            prefix,
            error,
        )
        return
    refused_certificate = isinstance(error, requests.exceptions.SSLError)
    address = f" at {session.plex_url}" if session else ""
    if session and not _note_plex_unreachable(session.plex_url, "certificate" if refused_certificate else "no reply"):
        logger.debug("{}Still can't reach Plex{} ({}).", prefix, address, error)
        return
    if refused_certificate:
        from .servers.connection_messages import ssl_failed_message

        why = f"Couldn't connect to Plex{address}. {ssl_failed_message(error)}"
    else:
        why = (
            f"Can't reach Plex{address} ({error}). Check that Plex is running and that the URL on the server's "
            "Connection tab is right (include http:// or https:// and the port, usually 32400)."
        )
    logger.error("{}{} Further failures are logged at debug level until Plex answers.", prefix, why)


def plex_server(config: Config):
    """Connect to a Plex server.

    Args:
        config: Configuration object

    Returns:
        PlexServer: The connected server

    Raises:
        ConnectionError: Plex didn't answer, or its certificate was refused.
    """
    prefix = _log_prefix(config)
    session = _PlexSession(config.plex_url, prefix)

    verify_ssl = config.plex_verify_ssl
    session.verify = verify_ssl
    if not verify_ssl:
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        if config.plex_url not in _unchecked_certificate_warned:
            _unchecked_certificate_warned.add(config.plex_url)
            logger.warning(
                "{}Plex's HTTPS certificate isn't checked: Verify SSL certificate is off on the server's "
                "Connection tab.",
                prefix,
            )

    from plexapi.server import PlexServer

    # The address stays out of these progress lines, which a user reads and shares; a failure names it.
    logger.info("{}Connecting to Plex...", prefix)
    logger.debug("{}Plex address: {}", prefix, config.plex_url)
    try:
        plex = PlexServer(
            config.plex_url,
            config.plex_token,
            timeout=config.plex_timeout,
            session=session,
        )
    except requests.exceptions.RequestException as e:
        # The retry has logged a missing reply. This is the rest: usually the 503 of a Plex that is still starting.
        if not isinstance(e, _NO_REPLY_ERRORS):
            _log_plex_failure(session, e)
        raise ConnectionError(f"Unable to connect to Plex server at {config.plex_url}: {e}") from e
    logger.info("{}Successfully connected to Plex", prefix)
    return plex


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
        server_display_name: The server's name, put in front of the log lines; None leaves it out.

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
            "{}Couldn't ask Plex for its library list, so no folder scan was requested: {}. "
            "Plex picks up the changes at its next scheduled scan, or when you scan the library yourself.",
            log_prefix,
            e,
        )
        return []

    # (location with a trailing slash, section key), longest first so more-specific mounts match before broader ones.
    # Also capture the section title so we can render "section 2 (TV Shows)"
    # in scan-trigger logs — integer alone is opaque to humans.
    section_locations: list[tuple[str, str]] = []
    section_titles: dict[str, str] = {}
    for section in sections:
        section_key = str(section.get("key", ""))
        section_title = str(section.get("title", ""))
        if section_key and section_title:
            section_titles[section_key] = section_title
        for loc in section.get("Location", []):
            loc_path = loc.get("path", "")
            if loc_path:
                section_locations.append((loc_path.rstrip("/") + "/", section_key))
    section_locations.sort(key=lambda t: len(t[0]), reverse=True)

    for unresolved in unresolved_paths:
        candidates = expand_path_mapping_candidates(unresolved, path_mappings) if path_mappings else [unresolved]
        scan_targets: set[tuple[str, str]] = set()

        for candidate in candidates:
            norm_candidate = candidate.rstrip("/") + "/"
            for loc_prefix, section_key in section_locations:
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
                        "{}Plex refused to scan the folder {!r} in library section {} (HTTP {}). "
                        "Plex picks up the changes at its next scheduled scan. "
                        "If this keeps happening, check that the token on the server's Connection tab "
                        "still has admin permissions.",
                        log_prefix,
                        scan_folder,
                        section_key,
                        scan_resp.status_code,
                    )
            except requests.RequestException as e:
                logger.warning(
                    "{}Couldn't ask Plex to scan the folder {!r}: {}. "
                    "Plex picks up the changes at its next scheduled scan, or when you scan the library yourself.",
                    log_prefix,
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


# The files a season's folder scan takes for episodes (markers/audio/season.py). It leaves out three of
# utils.VIDEO_EXTENSIONS, the app's one list: counting them changes which intros and credits are found, so that has to be
# measured first.
VIDEO_EXTENSIONS = utils.VIDEO_EXTENSIONS - {".m2ts", ".mpg", ".mpeg"}


def _log_unreadable_folder(error: OSError) -> None:
    logger.warning(
        "Couldn't read the folder {!r} ({}), so its files are left out. Check the folder's permissions.",
        error.filename,
        error.strerror,
    )


def _media_files_under(folder: str, cancel_check: Callable[[], bool] | None) -> list[str] | None:
    """Every media file under ``folder``, sorted; None when the job was cancelled first.

    Links are followed, and two links to one show give both paths, because a server may know the files by either. Only a
    link back to a folder the walk is already inside is skipped: it would list the same files over and over.

    A disc rip's ``BDMV`` folder is left out, and so is a folder inside one: it holds hundreds of clips that no server
    lists as videos, and each would get previews written beside it.
    """
    if "bdmv" in folder.lower().split("/"):
        return []
    found: list[str] = []
    folder = folder.rstrip("/") or "/"  # so that a subfolder's dirname is the folder os.walk gave
    # Each walked folder's own real path and those of the folders it was reached through.
    inside: dict[str, frozenset[str]] = {}
    for root, dirs, files in os.walk(folder, followlinks=True, onerror=_log_unreadable_folder):
        if cancel_check and cancel_check():
            return None
        parents = inside.get(os.path.dirname(root), frozenset())
        real = os.path.realpath(root)
        if real in parents:
            dirs.clear()
            continue
        inside[root] = parents | {real}
        dirs[:] = [d for d in dirs if d.lower() != "bdmv"]
        found.extend(os.path.join(root, f) for f in files if os.path.splitext(f)[1].lower() in utils.VIDEO_EXTENSIONS)
    return sorted(found)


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
        Flat list of file paths with directories replaced by their media files. When cancelled, only the paths dealt
        with by then; the files of the folder being walked are left out.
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
            media_files = _media_files_under(resolved_dir, cancel_check)
            if media_files is None:
                return expanded
            if media_files:
                if resolved_dir != path:
                    logger.info("Mapped directory '{}' -> '{}'", path, resolved_dir)
                logger.info("Expanded directory '{}' into {} media file(s)", resolved_dir, len(media_files))
                expanded.extend(media_files)
            else:
                logger.warning(
                    "No video files in folder {!r} (looked for {}; a disc rip's BDMV folder is left out). Skipped. "
                    "If you expected videos here, check the file extensions and folder permissions.",
                    resolved_dir,
                    ", ".join(sorted(utils.VIDEO_EXTENSIONS)),
                )
                expanded.append(path)
        else:
            expanded.append(path)
    return expanded
