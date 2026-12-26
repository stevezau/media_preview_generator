"""Path-mapping and library-selector helpers.

Path mappings translate between a file's path inside Plex
(``/media/movies/foo.mkv``) and its path on the local filesystem where
this tool can read it (``/data/movies/foo.mkv``). Different deployment
topologies (NAS-as-Plex, Docker bind mounts, mergefs unions) need
different mapping shapes. This module reads the settings for them and checks
the folders they name; :mod:`..path_mapping` translates the paths.

Also holds ``split_library_selectors`` which sorts user-provided library
strings into IDs vs. titles.
"""

import os
import re
import threading
import time
import unicodedata
from typing import Any

from loguru import logger

from ..utils import normalise_server_path


def _split_paths(mapping: str) -> list[str]:
    """The paths in a semicolon-separated mapping setting."""
    return [s.strip() for s in (mapping or "").split(";") if s.strip()]


def path_mapping_counts_differ(plex_mapping: str, local_mapping: str) -> bool:
    """Whether the two sides can't be paired up, so :func:`get_path_mapping_pairs` keeps only the first of each."""
    plex_count, local_count = len(_split_paths(plex_mapping)), len(_split_paths(local_mapping))
    return bool(plex_count and local_count) and local_count not in (1, plex_count)


def get_path_mapping_pairs(plex_mapping: str, local_mapping: str) -> list[tuple[str, str]]:
    """Parse path mapping config into (plex_root, local_root) pairs.

    Supports: (1) single pair when both are single values; (2) mergefs: multiple
    Plex roots (semicolon-separated) with one local path — all map to that path;
    (3) same count both sides — pair by index.

    Args:
        plex_mapping: Plex path(s), semicolon-separated for multiple.
        local_mapping: Local path(s), semicolon-separated or single.

    Returns:
        List of (plex_root, local_root) tuples to try in order.

    """
    plex_list = _split_paths(plex_mapping)
    local_list = _split_paths(local_mapping)
    if not plex_list or not local_list:
        return []
    if len(local_list) == 1:
        return [(plex_root, local_list[0]) for plex_root in plex_list]
    if len(plex_list) == len(local_list):
        return list(zip(plex_list, local_list, strict=True))
    # Mismatched lengths: use first of each (backward compat)
    return [(plex_list[0], local_list[0])]


# -----------------------------------------------------------------------------
# Path mappings (plex_prefix, local_prefix, optional webhook_prefixes)
# -----------------------------------------------------------------------------


def normalize_prefix(p: str) -> str:
    """Return path with forward slashes and no trailing slash (``/`` stays ``/``), for prefix matching.

    Also Unicode-NFC-normalises the path. Filesystems on Linux store
    bytes; macOS HFS+ canonicalises to NFD on write. A user on Linux
    typing a Japanese folder name into settings (NFC) wouldn't match
    an NFD-encoded path coming from an HFS+ source mount otherwise.
    NFC is a no-op for ASCII; the cost is negligible.
    """
    if not p:
        return p
    return unicodedata.normalize("NFC", p.replace("\\", "/").rstrip("/")) or "/"


def legacy_settings_to_path_mappings(plex_mapping: str, local_mapping: str) -> list[dict[str, Any]]:
    """Convert legacy semicolon pair config into path_mappings list."""
    pairs = get_path_mapping_pairs(plex_mapping or "", local_mapping or "")
    return [
        {"plex_prefix": plex_root, "local_prefix": local_root, "webhook_prefixes": []}
        for plex_root, local_root in pairs
    ]


def path_matches_prefix(path: str, prefix: str) -> bool:
    """Return True if path equals prefix or has prefix as a path prefix (no partial segment).

    Both sides are Unicode-NFC normalised before comparison so paths
    differing only in Unicode normal form (HFS+ NFD vs Linux/typed NFC)
    still match. A prefix of ``/`` matches every absolute path.
    """
    norm = normalize_prefix(prefix)
    if not norm:
        return False
    path = unicodedata.normalize("NFC", (path or "").strip().replace("\\", "/"))
    return path == norm or path.startswith(norm.rstrip("/") + "/")


def is_path_excluded(
    local_path: str,
    exclude_paths: list[dict[str, str]] | None,
) -> bool:
    """Return True if local_path is excluded by any rule (path prefix or regex).

    Rule and path are compared composed (NFC), so an accented folder matches whichever way the disk stores its name.
    A path rule of ``/`` matches nothing: it would turn the server off for every file, which is what the server's own
    switch is for.

    Args:
        local_path: Resolved local file path (as this app sees it).
        exclude_paths: A server's saved rules, each {"value": str, "type": "path"|"regex"}.

    Returns:
        True if the path should be skipped for preview generation.

    """
    if not local_path or not exclude_paths:
        return False
    path = unicodedata.normalize("NFC", normalise_server_path(local_path))
    for entry in exclude_paths:
        value = (entry.get("value") or "").strip()
        kind = (entry.get("type") or "path").strip().lower()
        if not value:
            continue
        if kind == "regex":
            try:
                if re.search(unicodedata.normalize("NFC", value), path):
                    return True
            except re.error:
                logger.warning(
                    "Skipping an invalid exclude-paths regex: {!r}. The other exclude rules are still active. "
                    "Open the Exclude paths tab of Edit server and either fix or delete this rule "
                    "(test regex syntax at regex101.com if unsure).",
                    value[:50],
                )
                continue
        else:
            prefix = normalize_prefix(normalise_server_path(value))
            if prefix != "/" and path_matches_prefix(path, prefix):
                return True
    return False


# How long a caller waits for a media folder to answer. A healthy disk or share lists one entry well within it.
_FOLDER_ANSWER_WAIT_S = 1.0
# How long a folder can go without answering before it counts as a problem. A busy disk or a sleeping one takes seconds.
FOLDER_STALLED_AFTER_S = 30.0


def _folder_issue(folder: str) -> str:
    """``"missing"``, ``"empty"`` or ``""`` (usable). Blocks for as long as the disk or share behind it does."""
    try:
        if not os.path.isdir(folder):
            return "missing"
        with os.scandir(folder) as entries:
            return "" if next(entries, None) is not None else "empty"
    except OSError:
        return "missing"


class _FolderCheck:
    """One folder's check on its own thread: a share whose server is down never returns from a listing.

    ``issue`` is the check before's until this one has finished: one slower than its caller waits still counts.
    """

    def __init__(self, folder: str, last_issue: str) -> None:
        self.issue = last_issue
        self._started = time.monotonic()
        self.thread = threading.Thread(target=self._run, args=(folder,), name="media-folder-check", daemon=True)
        self.thread.start()

    def _run(self, folder: str) -> None:
        self.issue = _folder_issue(folder)

    def answer(self, stalled_after_s: float) -> str:
        """The folder's last known issue, or ``"not_answering"`` once the check has run for ``stalled_after_s``.

        Waits until the check is ``_FOLDER_ANSWER_WAIT_S`` old at most.
        """
        self.thread.join(max(0.0, self._started + _FOLDER_ANSWER_WAIT_S - time.monotonic()))
        if self.thread.is_alive() and time.monotonic() - self._started >= stalled_after_s:
            return "not_answering"
        return self.issue


_folder_checks: dict[str, _FolderCheck] = {}
_folder_checks_lock = threading.Lock()


def _check_folder(folder: str) -> _FolderCheck:
    """The running check of ``folder``, else a new one. A stuck folder holds one thread, however often it's asked."""
    with _folder_checks_lock:
        check = _folder_checks.get(folder)
        if check is None or not check.thread.is_alive():
            check = _folder_checks[folder] = _FolderCheck(folder, check.issue if check else "")
        return check


def detect_unhealthy_media_mounts(
    path_mappings: list[dict[str, Any]], *, stalled_after_s: float | None = None
) -> list[dict[str, str]]:
    """Flag configured ``local_prefix`` mounts that look unusable.

    Returns a list of ``{"path", "issue"}`` dicts, one per distinct
    ``local_prefix`` that fails a sanity check:

    - ``"missing"``: the directory doesn't exist in this container.
    - ``"empty"``: the directory exists but has no entries. This is the
      stale-bind-mount signature: the container captured the empty local
      underlay before the network share was mounted, so every media read
      fails as "missing on disk" even though the host sees the files.
    - ``"not_answering"``: the check hasn't come back for
      ``stalled_after_s`` seconds (a stalled share or disk). A stuck check
      keeps running, so a later call sees how long it has been.

    A legitimately-empty disk would also be flagged, but this is an
    advisory signal (not a hard error), and an empty *media* mount is
    almost always a mount problem worth surfacing.

    Args:
        path_mappings: Mapping rows.
        stalled_after_s: None for :data:`FOLDER_STALLED_AFTER_S`.

    Returns:
        List of issue dicts; empty when every distinct local_prefix is
        present and non-empty.

    """
    folders = dict.fromkeys(
        local
        for mapping in path_mappings or []
        if isinstance(mapping, dict) and (local := str(mapping.get("local_prefix") or "").strip())
    )
    # Every check is started before any is waited for, so the caller waits once however many folders are stuck.
    checks = [(folder, _check_folder(folder)) for folder in folders]
    limit = FOLDER_STALLED_AFTER_S if stalled_after_s is None else stalled_after_s
    return [{"path": folder, "issue": issue} for folder, check in checks if (issue := check.answer(limit))]


def media_mount_issues(media_servers: list, *, stalled_after_s: float | None = None) -> list[dict[str, str]]:
    """:func:`detect_unhealthy_media_mounts` over every server's path mappings, switched-off servers included.

    Args:
        media_servers: The saved ``media_servers`` value; anything of the wrong type in it is skipped.
        stalled_after_s: As :func:`detect_unhealthy_media_mounts`.
    """
    mappings: list[dict[str, Any]] = []
    for server in media_servers if isinstance(media_servers, list) else []:
        rows = server.get("path_mappings") if isinstance(server, dict) else None
        if isinstance(rows, list):
            mappings.extend(rows)
    return detect_unhealthy_media_mounts(mappings, stalled_after_s=stalled_after_s)


def _is_library_id_value(value: str) -> bool:
    """Return True when a library selector value looks like a vendor library ID.

    Accepts the three shapes vendors actually use:
    - Plex section IDs: pure digits, e.g. ``"1"``, ``"42"``
    - Emby library IDs: pure digits, e.g. ``"3"``
    - Jellyfin library IDs: 32-char hex UUIDs (with or without dashes),
      e.g. ``"f137a2dd21bbc1b99aa5c0f6bf02a805"`` or
      ``"f137a2dd-21bb-c1b9-9aa5-c0f6bf02a805"``

    Why: previously this function only recognised digit-strings (the Plex
    convention), so Jellyfin UUIDs were silently bucketed as library
    *titles* by :func:`split_library_selectors`. Downstream the title
    filter doesn't apply on the multi-server scan path, so MPG fell back
    to enumerating ALL libraries on the server — a Jellyfin user picking
    "Movies" from the UI would actually scan everything, with no warning.
    """
    if not value:
        return False
    if value.isdigit():
        return True
    stripped = value.replace("-", "")
    if len(stripped) == 32 and all(c in "0123456789abcdefABCDEF" for c in stripped):
        return True
    return False


def split_library_selectors(values: Any) -> tuple[list[str], list[str]]:
    """Split mixed library selectors into section IDs and lowercased titles.

    Args:
        values: Sequence of selector values from settings/API payloads.

    Returns:
        Tuple of (`library_ids`, `library_titles`) with duplicates removed while
        preserving order.

    """
    if not isinstance(values, list):
        return [], []

    library_ids: list[str] = []
    library_titles: list[str] = []
    seen_ids = set()
    seen_titles = set()

    for raw_value in values:
        if raw_value is None:
            continue
        value = str(raw_value).strip()
        if not value:
            continue
        if _is_library_id_value(value):
            if value not in seen_ids:
                seen_ids.add(value)
                library_ids.append(value)
            continue
        title = value.lower()
        if title not in seen_titles:
            seen_titles.add(title)
            library_titles.append(title)

    return library_ids, library_titles
