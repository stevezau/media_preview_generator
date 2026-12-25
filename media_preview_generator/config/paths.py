"""Path-mapping and library-selector helpers.

The path-mapping layer translates between a file's path inside Plex
(``/media/movies/foo.mkv``) and its path on the local filesystem where
this tool can read it (``/data/movies/foo.mkv``). Different deployment
topologies (NAS-as-Plex, Docker bind mounts, mergefs unions) need
different mapping shapes. ``normalize_path_mappings`` turns them into
``[{plex_prefix, local_prefix, webhook_prefixes?}]`` rows; the resolvers
here also take raw per-server rows, whose server prefix is
``remote_prefix`` or legacy ``plex_prefix``.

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


def _normalize_prefix(p: str) -> str:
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


def normalize_path_mappings(settings: dict[str, Any]) -> list[dict[str, Any]]:
    """Build path_mappings list from settings (new format or legacy).

    New format: settings["path_mappings"] is a list of dicts with keys
    ``remote_prefix`` (or legacy ``plex_prefix``) and ``local_prefix``,
    plus optional ``webhook_prefixes`` (list of strings).
    Legacy: settings has plex_videos_path_mapping and plex_local_videos_path_mapping
    (semicolon-separated); converted to mapping rows with empty webhook_prefixes.

    The output always uses the legacy ``plex_prefix`` key. The resolvers
    in this module also accept raw per-server rows (either key), because
    ``MediaServer`` and ``PlexServer`` pass ``settings.json`` rows through
    without normalising them.

    Args:
        settings: Dict from settings.json or equivalent (e.g. ui_settings).

    Returns:
        List of mapping dicts: {"plex_prefix", "local_prefix", "webhook_prefixes"}.

    """
    raw = settings.get("path_mappings")
    if isinstance(raw, list) and len(raw) > 0:
        out = []
        for row in raw:
            if not isinstance(row, dict):
                continue
            # Accept either the modern ``remote_prefix`` (per-server
            # multi-vendor schema) or the legacy ``plex_prefix``. Without
            # this, an entry written by the multi-server code path would
            # be silently dropped here on its way into the legacy
            # resolver.
            plex = (row.get("remote_prefix") or row.get("plex_prefix") or "").strip()
            local = (row.get("local_prefix") or "").strip()
            if not plex or not local:
                continue
            web = row.get("webhook_prefixes")
            if isinstance(web, list):
                web = [s.strip() for s in web if s and str(s).strip()]
            else:
                web = []
            out.append({"plex_prefix": plex, "local_prefix": local, "webhook_prefixes": web})
        if out:
            return out
    # Legacy
    plex_str = (settings.get("plex_videos_path_mapping") or "").strip()
    local_str = (settings.get("plex_local_videos_path_mapping") or "").strip()
    if plex_str and local_str:
        return legacy_settings_to_path_mappings(plex_str, local_str)
    return []


# A drive letter ("D:", "D:\Media", "D:/Media") or a UNC share ("\\nas\media"): a path on a Windows server.
_WINDOWS_PATH_RE = re.compile(r"^(?:[A-Za-z]:(?:[\\/]|$)|\\\\[^\\/])")


def windows_native_path(prefix: str, path: str) -> str | None:
    """``path`` with backslashes, as a server on Windows stores it, when ``prefix`` is a Windows path; else None.

    The mapping helpers build every path with forward slashes, which a Plex on Windows never stores: its database
    names ``D:\\Media\\TV\\x.mkv``, and the loudness and chapter lookups compare paths exactly.

    Args:
        prefix: The mapping prefix ``path`` was built from, as the user typed it.
        path: The mapped path.
    """
    if not _WINDOWS_PATH_RE.match((prefix or "").strip()):
        return None
    native = path.replace("/", "\\")
    # A prefix typed with its trailing separator ("D:\") leaves a doubled one at the join; a UNC path keeps its two.
    head = "\\\\" if native.startswith("\\\\") else ""
    return head + re.sub(r"\\{2,}", r"\\", native[len(head) :])


def _path_matches_prefix(path: str, prefix: str) -> bool:
    """Return True if path equals prefix or has prefix as a path prefix (no partial segment).

    Both sides are Unicode-NFC normalised before comparison so paths
    differing only in Unicode normal form (HFS+ NFD vs Linux/typed NFC)
    still match. A prefix of ``/`` matches every absolute path.
    """
    norm = _normalize_prefix(prefix)
    if not norm:
        return False
    path = unicodedata.normalize("NFC", (path or "").strip().replace("\\", "/"))
    return path == norm or path.startswith(norm.rstrip("/") + "/")


def path_after_prefix(path: str, prefix: str) -> str:
    """What follows ``prefix``'s folders in a forward-slashed ``path`` under it, spelled as in ``path``.

    Counts folders: the two may be in different Unicode forms, whose lengths differ. The result starts with ``/``
    unless it is empty.
    """
    depth = prefix.rstrip("/").count("/") + 1
    return "".join(f"/{part}" for part in path.split("/")[depth:])


def swap_prefix(path: str, from_prefix: str, to_prefix: str) -> str | None:
    """Replace the folder ``from_prefix`` at the start of ``path`` with ``to_prefix``.

    The two are compared composed (NFC), but the rest of the path keeps the spelling it has in ``path``: a file copied
    from macOS is stored decomposed (NFD) and only opens under that name.

    Args:
        path: An absolute path, with either kind of slash.
        from_prefix: The folder to replace, as the user typed it.
        to_prefix: The folder to put there, as the user typed it.

    Returns:
        The path with forward slashes, or None when ``path`` isn't ``from_prefix`` or inside it.
    """
    if not _path_matches_prefix(path, from_prefix):
        return None
    base = to_prefix.replace("\\", "/").rstrip("/")
    rest = path_after_prefix(path.strip().replace("\\", "/"), _normalize_prefix(from_prefix)).lstrip("/")
    return f"{base}/{rest}" if rest else (base or "/")


def normalize_exclude_paths(
    raw: list[Any] | None,
) -> list[dict[str, str]]:
    """Normalize exclude_paths from settings into list of {value, type} dicts.

    Accepts list of dicts with value/type or list of strings (treated as path prefix).
    """
    if not raw or not isinstance(raw, list):
        return []
    out = []
    for entry in raw:
        if isinstance(entry, dict):
            value = (entry.get("value") or "").strip()
            kind = (entry.get("type") or "path").strip().lower()
            if not value:
                continue
            if kind not in ("path", "regex"):
                kind = "path"
            out.append({"value": value, "type": kind})
        elif isinstance(entry, str):
            value = entry.strip()
            if value:
                out.append({"value": value, "type": "path"})
    return out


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
        exclude_paths: List of {"value": str, "type": "path"|"regex"} from normalize_exclude_paths.

    Returns:
        True if the path should be skipped for preview generation.

    """
    if not local_path or not exclude_paths:
        return False
    path = unicodedata.normalize("NFC", os.path.normpath(local_path.strip()).replace("\\", "/"))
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
            prefix = _normalize_prefix(os.path.normpath(value))
            if prefix != "/" and _path_matches_prefix(path, prefix):
                return True
    return False


# How long a caller waits for a media folder to answer. A healthy disk or share lists one entry well within it.
_FOLDER_ANSWER_WAIT_S = 1.0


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
    """One folder's check on its own thread: a share whose server is down never returns from a listing."""

    def __init__(self, folder: str) -> None:
        self._issue = ""
        self._deadline = time.monotonic() + _FOLDER_ANSWER_WAIT_S
        self.thread = threading.Thread(target=self._run, args=(folder,), name="media-folder-check", daemon=True)
        self.thread.start()

    def _run(self, folder: str) -> None:
        self._issue = _folder_issue(folder)

    def answer(self) -> str:
        """The folder's issue, or ``"not_answering"``. Waits no later than the check's own deadline."""
        self.thread.join(max(0.0, self._deadline - time.monotonic()))
        return "not_answering" if self.thread.is_alive() else self._issue


_folder_checks: dict[str, _FolderCheck] = {}
_folder_checks_lock = threading.Lock()


def _check_folder(folder: str) -> _FolderCheck:
    """The running check of ``folder``, else a new one. A stuck folder holds one thread, however often it's asked."""
    with _folder_checks_lock:
        check = _folder_checks.get(folder)
        if check is None or not check.thread.is_alive():
            check = _folder_checks[folder] = _FolderCheck(folder)
        return check


def detect_unhealthy_media_mounts(path_mappings: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Flag configured ``local_prefix`` mounts that look unusable.

    Returns a list of ``{"path", "issue"}`` dicts, one per distinct
    ``local_prefix`` that fails a sanity check:

    - ``"missing"``: the directory doesn't exist in this container.
    - ``"empty"``: the directory exists but has no entries. This is the
      stale-bind-mount signature: the container captured the empty local
      underlay before the network share was mounted, so every media read
      fails as "missing on disk" even though the host sees the files.
    - ``"not_answering"``: the check hasn't come back within
      :data:`_FOLDER_ANSWER_WAIT_S` seconds (a stalled share or disk).

    A legitimately-empty disk would also be flagged, but this is an
    advisory signal (not a hard error), and an empty *media* mount is
    almost always a mount problem worth surfacing.

    Args:
        path_mappings: List from :func:`normalize_path_mappings`.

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
    return [{"path": folder, "issue": issue} for folder, check in checks if (issue := check.answer())]


def media_mount_issues(media_servers: list) -> list[dict[str, str]]:
    """:func:`detect_unhealthy_media_mounts` over every server's path mappings, switched-off servers included.

    Args:
        media_servers: The saved ``media_servers`` value; anything of the wrong type in it is skipped.
    """
    mappings: list[dict[str, Any]] = []
    for server in media_servers if isinstance(media_servers, list) else []:
        rows = server.get("path_mappings") if isinstance(server, dict) else None
        if isinstance(rows, list):
            mappings.extend(rows)
    return detect_unhealthy_media_mounts(mappings)


def path_to_canonical_local(path: str, path_mappings: list[dict[str, Any]]) -> str:
    """Map any path (Plex, webhook, or local) to canonical local path.

    Uses the first matching mapping: the server prefix (``remote_prefix``,
    or legacy ``plex_prefix``) or any webhook_prefix is replaced by
    local_prefix, and the rest of the path keeps its own spelling. If no
    mapping matches, the path is returned unchanged (treated as already local).

    Args:
        path: Absolute path as seen by Plex, webhook, or this app.
        path_mappings: Normalized rows or raw per-server rows (``remote_prefix`` or legacy ``plex_prefix``).

    Returns:
        Path in the form this app can use for file access / comparison.

    """
    if not path or not path_mappings:
        return path or ""
    path = path.strip().replace("\\", "/")
    for m in path_mappings:
        local_prefix = m.get("local_prefix") or ""
        if not local_prefix:
            continue
        server_prefix = m.get("remote_prefix") or m.get("plex_prefix") or ""
        for prefix in (server_prefix, *(m.get("webhook_prefixes") or [])):
            mapped = swap_prefix(path, prefix, local_prefix)
            if mapped is not None:
                return mapped
    return path


def expand_path_mapping_candidates(path: str, path_mappings: list[dict[str, Any]]) -> list[str]:
    """Return equivalent path candidates across all configured mapping rows.

    This helper expands a single input path into every plausible equivalent path
    using each mapping row. It is used for webhook matching so paths like
    ``/data/...`` can be tested against all mapped Plex roots (for example
    ``/disk...``, ``/disk2...``), not just the first matching row.

    Args:
        path: Absolute path reported by webhook/Plex/app.
        path_mappings: Normalized rows or raw per-server rows (``remote_prefix`` or legacy ``plex_prefix``).

    Returns:
        Ordered unique list of candidate paths. The original input path is first. A mapped name with accents keeps
        its own spelling, which is how the server stores it, followed by the composed (NFC) one.

    """
    if not path:
        return []

    cleaned_path = str(path).strip().replace("\\", "/")
    if not cleaned_path:
        return []
    if not path_mappings:
        return [cleaned_path]

    candidates = [cleaned_path]
    seen = {cleaned_path}

    def _add_mapped_candidate(source_prefix: str, target_prefix: str) -> None:
        if not target_prefix:
            return
        mapped = swap_prefix(cleaned_path, source_prefix, target_prefix)
        if mapped is None:
            return
        for candidate in (mapped, unicodedata.normalize("NFC", mapped)):
            for form in (candidate, windows_native_path(target_prefix, candidate)):
                if form and form not in seen:
                    seen.add(form)
                    candidates.append(form)

    for mapping in path_mappings:
        plex_prefix = mapping.get("remote_prefix") or mapping.get("plex_prefix") or ""
        local_prefix = mapping.get("local_prefix") or ""
        webhook_prefixes = mapping.get("webhook_prefixes") or []

        # Bidirectional Plex/local expansion for all rows.
        _add_mapped_candidate(plex_prefix, local_prefix)
        _add_mapped_candidate(local_prefix, plex_prefix)

        # Webhook aliases should fan out into both local and Plex forms.
        for webhook_prefix in webhook_prefixes:
            _add_mapped_candidate(webhook_prefix, local_prefix)
            _add_mapped_candidate(webhook_prefix, plex_prefix)
            _add_mapped_candidate(local_prefix, webhook_prefix)
            _add_mapped_candidate(plex_prefix, webhook_prefix)

    return candidates


def plex_path_to_local(path: str, path_mappings: list[dict[str, Any]]) -> str:
    """Map a Plex-reported path to local path (for file access)."""
    return path_to_canonical_local(path, path_mappings)


def local_path_to_webhook_aliases(path: str, path_mappings: list[dict[str, Any]]) -> list[str]:
    """Return webhook-style paths that could refer to the same file as the given local path.

    Used when matching webhook payloads (e.g. /data/...) to Plex items whose
    location is a specific disk (e.g. /disk1/...). For each mapping where
    path starts with local_prefix and webhook_prefixes is set, returns path with
    local_prefix replaced by that webhook prefix.

    Args:
        path: Local path (e.g. /disk1/Movies/foo.mkv).
        path_mappings: List from normalize_path_mappings().

    Returns:
        List of paths in webhook form (e.g. [/data/Movies/foo.mkv]).

    """
    if not path or not path_mappings:
        return []
    path = unicodedata.normalize("NFC", (path or "").strip().replace("\\", "/"))
    out = []
    for m in path_mappings:
        local_prefix = _normalize_prefix(m.get("local_prefix") or "")
        if not local_prefix or not _path_matches_prefix(path, local_prefix):
            continue
        for wp in m.get("webhook_prefixes") or []:
            wp = _normalize_prefix(wp)
            if not wp or wp == local_prefix:
                continue
            rest = path[len(local_prefix) :].lstrip("/")
            alias = f"{wp.rstrip('/')}/{rest}" if rest else (wp or "/")
            out.append(alias)
    return out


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
