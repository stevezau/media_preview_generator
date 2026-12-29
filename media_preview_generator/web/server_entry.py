"""Checks on what a media server entry may hold: its sign-in, its address and a Jellyfin config folder."""

import os
from typing import NamedTuple

from urllib3.util import parse_url

from ..allowed_paths import clean_absolute_path

FULL_PATH_NEEDED = "Enter the full path, starting with /."
INVALID_PATH = f"Invalid path. {FULL_PATH_NEEDED}"
ADDRESS_NEEDS_TOKEN = (
    "The server's address changed, so enter its token or sign in again. "
    "A saved token is only sent to the address it was saved with."
)
SECRET_AUTH_KEYS = ("token", "api_key", "password", "access_token")
REDACTED_PLACEHOLDER = "***REDACTED***"


class InvalidPayload(Exception):
    """A request body that can't be saved; the message goes back to the caller."""


def _merge_auth(existing: dict, incoming: dict | None) -> dict:
    """Apply incoming auth fields without clobbering retained secrets.

    The UI round-trips the redacted form when editing — fields that come
    back as ``"***REDACTED***"`` mean "keep what's there"; any other
    value (including empty string) overrides. This avoids the foot-gun
    where saving an edit silently wipes the user's token.
    """
    merged = dict(existing or {})
    if not isinstance(incoming, dict):
        return merged
    for key, value in incoming.items():
        if key in SECRET_AUTH_KEYS and value == REDACTED_PLACEHOLDER:
            continue  # keep existing secret
        merged[key] = value
    return merged


def _origin(url: str) -> tuple[str, str, int | None] | None:
    """The scheme, host and port a URL sends requests to, or None when it can't be read.

    Read with the parser ``requests`` connects by: ``urllib`` finds another host in an address like
    ``http://one\\@two``, and the saved secret would go to the one it didn't see.
    """
    try:
        parsed = parse_url(url)
    except ValueError:
        return None
    return parsed.scheme or "", parsed.host or "", parsed.port or {"http": 80, "https": 443}.get(parsed.scheme or "")


def auth_block(data: dict, base: dict, url: str, *, is_update: bool) -> dict:
    """The entry's ``auth``: posted fields over the stored ones.

    A saved secret only goes to the address it was saved with. When the URL moves to another scheme, host or port the
    request has to carry a secret itself, and the stored ones are dropped.
    """
    posted = data.get("auth")
    stored = dict(base.get("auth") or {})
    if is_update and posted is not None:
        auth = _merge_auth(stored, posted)
    else:
        auth = dict(posted) if isinstance(posted, dict) else dict(stored)

    saved_url = str(base.get("url") or "")
    if not base or url == saved_url or (_origin(url) and _origin(url) == _origin(saved_url)):
        return auth
    if not any(stored.get(key) for key in SECRET_AUTH_KEYS):
        return auth
    sent = {
        key
        for key in SECRET_AUTH_KEYS
        if isinstance(posted, dict) and posted.get(key) and posted[key] != REDACTED_PLACEHOLDER
    }
    if not sent:
        raise InvalidPayload(ADDRESS_NEEDS_TOKEN)
    return {key: value for key, value in auth.items() if key not in SECRET_AUTH_KEYS or key in sent}


class JellyfinFolderCheck(NamedTuple):
    """What :func:`check_jellyfin_config_folder` found. ``error`` is ``""`` when the app can use the folder."""

    exists: bool = False
    valid: bool = False
    writable: bool = False
    error: str = ""


def check_jellyfin_config_folder(raw_path: str) -> JellyfinFolderCheck:
    """Check that a typed path is a Jellyfin config folder the app can write into (off-media trickplay).

    The folder is an admin-chosen mount with no fixed allowed root, so the typed path is checked directly.
    """
    from ..output.jellyfin_trickplay import jellyfin_config_data_marker, looks_like_jellyfin_config_dir

    path = clean_absolute_path(raw_path)
    if path is None:
        return JellyfinFolderCheck(error=INVALID_PATH)
    probe = os.path.realpath(path)
    if not os.path.isdir(probe):
        return JellyfinFolderCheck(error="Folder not found in this container")
    writable = os.access(probe, os.W_OK)
    if not looks_like_jellyfin_config_dir(probe):
        marker = jellyfin_config_data_marker()
        return JellyfinFolderCheck(
            exists=True,
            writable=writable,
            error=(
                f"This doesn't look like Jellyfin's config folder: it has no '{marker}/', 'plugins/' or "
                "'config/' inside. Use the folder mounted into Jellyfin as /config "
                f"(the one containing '{marker}/')."
            ),
        )
    if not writable:
        return JellyfinFolderCheck(
            exists=True,
            valid=True,
            error="This app can't write to that folder. Check PUID and PGID, and that it isn't mounted :ro.",
        )
    return JellyfinFolderCheck(exists=True, valid=True, writable=True)
