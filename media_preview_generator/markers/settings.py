"""Intro & Credits settings: defaults, validation and typed accessors.

Global detection settings live in ``settings.json["markers"]``; what each server receives lives in
``media_servers[].markers``. Validation normalises both blocks so readers never see partial shapes.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any

from loguru import logger

from ..marker_types import Source
from ..plex_db.remote import node_in_use
from .sources.theintrodb import sendable_api_key

SOURCE_IDS: tuple[str, ...] = (
    "chapters",
    "theintrodb",
    "introdb",
    "skipdb",
    "season_audio",
    "credits_text",
    "server_markers",
)
SHARE_MODES: tuple[str, ...] = ("sure", "mine")
ON_PLEX_REDETECT_VALUES: tuple[str, ...] = ("restore", "keep_plex")
ON_EMBY_REDETECT_VALUES: tuple[str, ...] = ("restore", "keep_emby")
# The credit text search windows Settings offers (seconds from the end of the file); None is Automatic.
CREDITS_WINDOW_VALUES_S: tuple[int, ...] = (300, 600, 900, 1200, 1800)
_CREDITS_WINDOW_KEYS: tuple[str, ...] = ("tv_s", "movie_s")
SECRET_MASK = "****"
_API_KEY_MAX_LEN = 200
# Sports libraries are excluded by default: no source covers them. Name-based because no vendor
# exposes a "sports" library kind; an explicit library_ids choice always wins.
_SPORTS_NAME_RE = re.compile(r"\bsports?\b", re.IGNORECASE)

DEFAULT_GLOBAL_MARKERS: dict[str, Any] = {
    "detect": {"intro": True, "credits": True, "recap": False},
    "credits_window": {"tv_s": None, "movie_s": None},
    "sources": [
        {"id": "chapters", "enabled": True},
        {"id": "theintrodb", "enabled": False, "api_key": ""},
        {"id": "introdb", "enabled": True},
        {"id": "skipdb", "enabled": True},
        {"id": "season_audio", "enabled": True},
        {"id": "credits_text", "enabled": True},
        {"id": "server_markers", "enabled": True},
    ],
}


def default_plex_agent() -> dict[str, Any]:
    """The default Plex database node block: none chosen, so the database is written in this process."""
    return {"enabled": False, "node_id": None}


def default_server_markers(server_type: str) -> dict[str, Any]:
    """Return the default per-server ``markers`` block for a server type.

    Args:
        server_type: ``plex``, ``emby`` or ``jellyfin``.

    Returns:
        A fresh dict; Plex servers also get the ``plex`` sub-block, Emby servers the ``emby`` one.
    """
    block: dict[str, Any] = {"enabled": False, "library_ids": None}
    if server_type == "plex":
        block["plex"] = {
            "db_write_confirmed_at": None,
            "on_plex_redetect": "restore",
            "agent": default_plex_agent(),
        }
    if server_type == "emby":
        block["emby"] = {"on_emby_redetect": "restore"}
    return block


@dataclass(frozen=True)
class SourceSetting:
    """One evidence source as configured by the user."""

    id: str
    enabled: bool
    # repr=False: this dataclass's default repr is used in log lines and test-failure output
    # (e.g. an assertion diff on a GlobalMarkersSettings), and it must never print the secret.
    api_key: str = field(default="", repr=False)
    # TheIntroDB only: send this app's own confident markers upstream, and which ones ("sure" or "mine").
    share: bool = False
    share_mode: str = "sure"


@dataclass(frozen=True)
class GlobalMarkersSettings:
    """Typed view of ``settings.json["markers"]``."""

    detect_intro: bool
    detect_credits: bool
    detect_recap: bool
    sources: tuple[SourceSetting, ...]
    # How far from the end of a file credit text detection looks, in seconds; None = Automatic (the detector's own
    # 450 s for a TV episode, 900 s for a movie or a file of unknown kind).
    credits_tv_s: int | None = None
    credits_movie_s: int | None = None

    def source(self, source_id: str) -> SourceSetting | None:
        """Return the setting for ``source_id`` or None."""
        return next((s for s in self.sources if s.id == source_id), None)

    def source_enabled(self, source_id: str) -> bool:
        """Whether ``source_id`` is enabled."""
        s = self.source(source_id)
        return bool(s and s.enabled)

    @property
    def reads_credit_text(self) -> bool:
        """Whether a run has credit text read a file: credits are detected and the source is on."""
        return self.detect_credits and self.source_enabled(Source.CREDITS_TEXT.value)

    @property
    def matches_season_audio(self) -> bool:
        """Whether a run compares a file's audio across its season: intros are detected and the source is on."""
        return self.detect_intro and self.source_enabled(Source.SEASON_AUDIO.value)

    def ordered_enabled_sources(self) -> tuple[str, ...]:
        """Enabled source ids in the user's order (also the timestamp precedence order)."""
        return tuple(s.id for s in self.sources if s.enabled)

    def detection_fingerprint(self) -> str:
        """Hash of everything that changes a decision (excludes secrets).

        ``bool(s.api_key)`` — never the key itself — is part of the hash: TheIntroDB going from
        "no key" to "has a key" (or vice versa) flips it from unusable to usable, which changes
        what evidence a re-detection run can gather, even though ``enabled`` didn't change. Two
        different real keys hash identically, so rotating the key alone doesn't force
        re-detection.

        The credit text window is part of the hash, but only once it is not Automatic: an install that never
        touches it keeps the hash it has always had, so nothing is restamped on upgrade. Changing it changes the
        credits answer, so decisions made on another window are made again.

        Locks are not part of it, and that is not an oversight. A lock is applied after the rules have run —
        ``decide()`` takes it as a separate argument and a locked marker wins whatever the evidence says — so it
        changes nothing this hash is for: whether a file's *stored decision* was reached under different rules and has
        to be reached again.

        Returns:
            A stable sha1 hex digest.
        """
        payload = {
            "detect": [self.detect_intro, self.detect_credits, self.detect_recap],
            # A removed setting's one remaining value. Still hashed, so an install that was at "medium" keeps the hash
            # it had, and one that was at "high" decides its files again.
            "publish_when": "medium",
            "sources": [[s.id, s.enabled, bool(s.api_key)] for s in self.sources],
        }
        if self.credits_tv_s is not None or self.credits_movie_s is not None:
            payload["credits_window"] = [self.credits_tv_s, self.credits_movie_s]
        return hashlib.sha1(json.dumps(payload, sort_keys=True).encode(), usedforsecurity=False).hexdigest()


@dataclass(frozen=True)
class ServerMarkersSettings:
    """Typed view of ``media_servers[].markers``."""

    enabled: bool
    library_ids: tuple[str, ...] | None
    db_write_confirmed_at: str | None
    on_plex_redetect: str
    on_emby_redetect: str = "restore"
    # The Plex database node beside a Plex on another machine (``plex_db.remote``). The server stores only
    # which node it is (``agent_node_id``); the address and key are read from that node's record.
    agent_enabled: bool = False
    agent_url: str = ""
    # repr=False: this dataclass's default repr reaches log lines and test-failure output, like TheIntroDB's key.
    agent_token: str = field(default="", repr=False)
    agent_node_id: str | None = None
    agent_node_name: str = ""
    # False when the node is turned off on the Nodes page: nothing is then sent to it (``plex_db.remote.node_refusal``).
    agent_node_enabled: bool = True

    @property
    def keeps_server_markers(self) -> bool:
        """Whether the server's own markers of a type stay instead of ours ("Keep Plex's", "Keep Emby's").

        Each server type loads only its own block, so the other vendor's field is always its default.
        """
        return self.on_plex_redetect == "keep_plex" or self.on_emby_redetect == "keep_emby"


def _switch(raw: dict, stored: object, key: str, default: bool, name: str) -> tuple[bool, str]:
    """Read one on/off switch of a posted block.

    Only a new value is refused, like TheIntroDB's key: a stored one that isn't a boolean (a hand-edited settings.json)
    reads as ``default`` on its own, so it can't make the whole block invalid on load or refuse an unrelated save.

    Args:
        raw: The posted object holding the switch.
        stored: The stored object it replaces (any shape; ``raw`` itself when a stored block is loaded).
        key: The switch's key in both.
        default: Its value when ``raw`` doesn't have it, or only repeats a stored one that can't be read.
        name: What the switch is called in the message.

    Returns:
        ``(value, "")`` on success, ``(default, message)`` on error.
    """
    value = raw.get(key, default)
    if isinstance(value, bool):
        return value, ""
    kept = stored.get(key, default) if isinstance(stored, dict) else default
    if isinstance(kept, bool) or value != kept:
        return default, f"{name} must be true or false"
    logger.warning(
        "Ignoring an invalid Intro & Credits switch in settings.json ({} must be true or false); using {} instead.",
        name,
        str(default).lower(),
    )
    return default, ""


def _share_fields(share: bool, mode: str) -> dict[str, Any]:
    """The sharing keys to store.

    None while both are at their defaults, so a stored block that never used sharing is unchanged.
    """
    return {"share": share, "share_mode": mode} if share or mode != "sure" else {}


def _normalise_sources(raw_sources: Any, existing_sources: Any) -> tuple[list[dict] | None, str]:
    """Validate a posted ``sources`` list and fill in defaults for anything the user omitted.

    Three things happen here that aren't obvious from the validation loop alone:

    1. **Default injection** — any ``SOURCE_IDS`` entry missing from ``raw_sources`` (including
       the whole list being omitted, i.e. ``None``) is appended from ``DEFAULT_GLOBAL_MARKERS``,
       so callers never have to handle a partial list.
    2. **Ordering** — the user's posted order is preserved for entries they sent; only the
       appended defaults fall back to ``DEFAULT_GLOBAL_MARKERS``'s order. This is also the
       source-precedence order (:meth:`GlobalMarkersSettings.ordered_enabled_sources`).
    3. **Mask resolution** — TheIntroDB's ``api_key`` is the one secret in this block.
       ``existing_key`` (read from ``existing_sources``) is what a posted ``****`` resolves to, and
       also what fills in when the ``theintrodb`` entry — or ``api_key`` on it, or the whole
       ``sources`` list — is missing entirely, so a save that doesn't touch this field can never
       silently drop the stored key.

    Args:
        raw_sources: The posted ``sources`` value (``None`` when the whole block was omitted).
        existing_sources: The stored ``sources`` list, used only to recover TheIntroDB's key.

    Returns:
        ``(sources, "")`` on success, ``(None, message)`` on error.
    """
    existing_entries = existing_sources if isinstance(existing_sources, list) else []
    existing_by_id = {s["id"]: s for s in existing_entries if isinstance(s, dict) and s.get("id") in SOURCE_IDS}
    existing_tidb = existing_by_id.get("theintrodb", {})
    existing_key = str(existing_tidb.get("api_key") or "")
    existing_share = existing_tidb.get("share") is True
    existing_mode = str(existing_tidb["share_mode"]) if existing_tidb.get("share_mode") in SHARE_MODES else "sure"
    if raw_sources is None:
        defaults = copy.deepcopy(DEFAULT_GLOBAL_MARKERS["sources"])
        for s in defaults:
            if s["id"] == "theintrodb":
                s["api_key"] = existing_key
                s.update(_share_fields(existing_share, existing_mode))
        return defaults, ""
    if not isinstance(raw_sources, list):
        return None, "markers.sources must be a list"
    default_enabled = {default["id"]: default["enabled"] for default in DEFAULT_GLOBAL_MARKERS["sources"]}
    seen: set[str] = set()
    out: list[dict] = []
    for raw in raw_sources:
        if not isinstance(raw, dict):
            return None, "markers.sources entries must be objects"
        sid = raw.get("id")
        if sid not in SOURCE_IDS:
            return None, f"markers.sources: unknown source id {sid!r}"
        if sid in seen:
            return None, f"markers.sources: duplicate source id {sid!r}"
        seen.add(sid)
        existing = existing_by_id.get(sid)
        enabled, err = _switch(raw, existing, "enabled", default_enabled[sid], f"markers.sources: {sid} enabled")
        if err:
            return None, err
        entry: dict[str, Any] = {"id": sid, "enabled": enabled}
        if sid == "theintrodb":
            key = raw.get("api_key", existing_key)
            key = existing_key if key == SECRET_MASK else str(key or "").strip()
            # Only a new key is checked: a stored one that no longer passes must not make the whole block invalid on
            # load (every Intro & Credits setting would fall back to the defaults) or refuse every later save; the
            # client refuses to send it and the job says so.
            if key and key != existing_key and not (len(key) <= _API_KEY_MAX_LEN and sendable_api_key(key)):
                return (
                    None,
                    "markers.sources: theintrodb api_key must be up to 200 printable ASCII characters with no spaces",
                )
            entry["api_key"] = key
            mode = raw.get("share_mode", existing_mode)
            if mode not in SHARE_MODES:
                return None, "markers.sources: theintrodb share_mode must be 'sure' or 'mine'"
            share, err = _switch(raw, existing, "share", existing_share, "markers.sources: theintrodb share")
            if err:
                return None, err
            entry.update(_share_fields(share, mode))
        out.append(entry)
    for default in DEFAULT_GLOBAL_MARKERS["sources"]:
        if default["id"] not in seen:
            entry = copy.deepcopy(default)
            if entry["id"] == "theintrodb":
                entry["api_key"] = existing_key
                entry.update(_share_fields(existing_share, existing_mode))
            out.append(entry)
    return out, ""


def validate_global(raw: object, existing: object) -> tuple[dict | None, str]:
    """Validate and normalise a posted global ``markers`` block.

    Keys it doesn't know are dropped, including ``publish_when``: an older settings.json (or client) still has it, and
    every decision is now made the way "medium" decided, whatever it says.

    Args:
        raw: The posted block.
        existing: The stored block (used to keep the TheIntroDB key when ``****`` is posted back, and to tell a new
            switch value from a stored one that can't be read).

    Returns:
        ``(block, "")`` on success, ``(None, message)`` on error.
    """
    if not isinstance(raw, dict):
        return None, "markers must be an object"
    detect_raw = raw.get("detect", {})
    if not isinstance(detect_raw, dict):
        return None, "markers.detect must be an object"
    stored = existing if isinstance(existing, dict) else {}
    detect: dict[str, bool] = {}
    for key, default in DEFAULT_GLOBAL_MARKERS["detect"].items():
        detect[key], err = _switch(detect_raw, stored.get("detect"), key, default, f"markers.detect.{key}")
        if err:
            return None, err
    sources, err = _normalise_sources(raw.get("sources"), stored.get("sources"))
    if err:
        return None, err
    credits_window, err = _normalise_credits_window(raw.get("credits_window"))
    if err:
        return None, err
    return {
        "detect": detect,
        "credits_window": credits_window,
        "sources": sources,
    }, ""


def _normalise_credits_window(raw: object) -> tuple[dict | None, str]:
    """Validate a posted ``markers.credits_window``.

    Args:
        raw: The posted value: None or absent (both Automatic), or ``{"tv_s": .., "movie_s": ..}`` where each is None
            (Automatic) or one of :data:`CREDITS_WINDOW_VALUES_S`. A key left out is Automatic.

    Returns:
        ``(block, "")`` on success, ``(None, message)`` on error.
    """
    if raw is None:
        return dict(DEFAULT_GLOBAL_MARKERS["credits_window"]), ""
    allowed = ", ".join(str(v) for v in CREDITS_WINDOW_VALUES_S)
    if not isinstance(raw, dict):
        return None, "markers.credits_window must be an object"
    unknown = sorted(str(k) for k in raw if k not in _CREDITS_WINDOW_KEYS)
    if unknown:
        return None, f"markers.credits_window has unknown keys: {', '.join(unknown)}"
    out: dict[str, int | None] = {}
    for key in _CREDITS_WINDOW_KEYS:
        value = raw.get(key)
        # type() is int: a bool is an int and 300.0 == 300, but neither is a window the UI offers.
        if value is not None and not (type(value) is int and value in CREDITS_WINDOW_VALUES_S):
            return None, f"markers.credits_window.{key} must be null (Automatic) or one of {allowed} (seconds)"
        out[key] = value
    return out, ""


def _stored_agent(existing: object) -> dict:
    """The stored ``markers.plex.agent`` block ({} when there is none)."""
    if not isinstance(existing, dict):
        return {}
    plex = existing.get("plex")
    agent = plex.get("agent") if isinstance(plex, dict) else None
    return agent if isinstance(agent, dict) else {}


def _node_choice_error(node_id: str) -> str:
    """Why a newly chosen node can't open a Plex server's database ("" when it can, or isn't known yet)."""
    from ..nodes import protocol
    from ..nodes.registry import get_registry
    from ..nodes.settings import find_node, stored_nodes

    if find_node(stored_nodes(), node_id) is None:
        return "That node isn't on the Nodes page any more. Choose another node or add it again."
    view = get_registry().view(node_id)
    # Roles are known once the node has answered; an old Plex helper only has this role.
    if view is not None and view.roles and protocol.ROLE_PLEX_DB not in view.roles:
        return (
            f"{view.name or 'That node'} doesn't have its Plex database role turned on. Start it with that role "
            "(NODE_ROLES=worker,plex_db), or choose another node."
        )
    return ""


def _normalise_agent(raw: object, stored: dict) -> tuple[dict | None, str]:
    """Validate a posted Plex database node choice (``{"enabled", "node_id"}``).

    The address and key live on the node's record (Nodes page); a server only says which node opens its database.
    Only a newly chosen node is looked up: a stored choice is never re-checked on load, so a hand-edited nodes list
    can't make the server's whole Intro & Credits block fall back to its defaults. For the same reason a stored
    block that is switched on with no node (an old Plex helper the v24 upgrade couldn't move) is kept: its server
    is refused with "no node" rather than opening this app's own copy of the database.

    Args:
        raw: The posted ``markers.plex.agent`` value (None → the stored node, switched off).
        stored: The stored ``markers.plex.agent`` block ({} when there is none).

    Returns:
        ``(block, "")`` on success, ``(None, message)`` on error.
    """
    stored_id = str(stored.get("node_id") or "").strip() or None
    if raw is None:
        return {"enabled": False, "node_id": stored_id}, ""
    if not isinstance(raw, dict):
        return None, "markers.plex.agent must be an object"
    node_raw = raw.get("node_id", stored_id)
    node_id = str(node_raw).strip() if node_raw else None
    # Its stored value is the default, and one that can't be read counts as on unless it is empty: off would open this
    # app's own copy of the database instead of the chosen node's.
    enabled, err = _switch(raw, stored, "enabled", bool(stored.get("enabled")), "markers.plex.agent.enabled")
    if err:
        return None, err
    kept_without_node = bool(stored.get("enabled")) and stored_id is None
    if enabled and not node_id and not kept_without_node:
        return None, "Choose the node that opens this Plex server's database before turning it on"
    if node_id and node_id != stored_id:
        err = _node_choice_error(node_id)
        if err:
            return None, err
    return {"enabled": enabled, "node_id": node_id}, ""


def chosen_node_error(block: object, existing: object) -> str:
    """Why the Plex database node newly chosen in a validated ``markers`` block can't open the database ("" if it can).

    Run again under the settings lock before saving: the block was validated before it, and a Remove of that node
    landing in between would leave the server on a node that is gone.

    Args:
        block: The validated per-server ``markers`` block.
        existing: The stored block it replaces (None for a new server).

    Returns:
        The message to refuse the save with, or "".
    """
    node_id = _stored_agent(block).get("node_id")
    if not node_id or node_id == _stored_agent(existing).get("node_id"):
        return ""
    return _node_choice_error(str(node_id))


def validate_server(raw: object, server_type: str, existing: object = None) -> tuple[dict | None, str]:
    """Validate and normalise a per-server ``markers`` block.

    Args:
        raw: The posted block (None → defaults).
        server_type: ``plex``, ``emby`` or ``jellyfin``.
        existing: The stored block, used only to tell a newly chosen Plex database node, or a new switch value, from
            the stored one.

    Returns:
        ``(block, "")`` on success, ``(None, message)`` on error.
    """
    if raw is None:
        return default_server_markers(server_type), ""
    if not isinstance(raw, dict):
        return None, "markers must be an object"
    library_ids_raw = raw.get("library_ids")
    library_ids: list[str] | None = None
    if library_ids_raw is not None:
        if not isinstance(library_ids_raw, list):
            return None, "markers.library_ids must be a list or null"
        library_ids = list(dict.fromkeys(str(x) for x in library_ids_raw))
    enabled, err = _switch(raw, existing, "enabled", False, "markers.enabled")
    if err:
        return None, err
    block: dict[str, Any] = {"enabled": enabled, "library_ids": library_ids}
    if server_type == "plex":
        plex_raw = raw.get("plex") or {}
        if not isinstance(plex_raw, dict):
            return None, "markers.plex must be an object"
        redetect = plex_raw.get("on_plex_redetect", "restore")
        if redetect not in ON_PLEX_REDETECT_VALUES:
            return None, "markers.plex.on_plex_redetect must be 'restore' or 'keep_plex'"
        confirmed = plex_raw.get("db_write_confirmed_at")
        confirmed = str(confirmed) if confirmed else None
        if block["enabled"] and not confirmed:
            return None, "Confirm the Plex database write before turning on Intro & Credits for this Plex server"
        agent, err = _normalise_agent(plex_raw.get("agent"), _stored_agent(existing))
        if err or agent is None:
            return None, err
        block["plex"] = {"db_write_confirmed_at": confirmed, "on_plex_redetect": redetect, "agent": agent}
    if server_type == "emby":
        emby_raw = raw.get("emby") or {}
        if not isinstance(emby_raw, dict):
            return None, "markers.emby must be an object"
        redetect = emby_raw.get("on_emby_redetect", "restore")
        if redetect not in ON_EMBY_REDETECT_VALUES:
            return None, "markers.emby.on_emby_redetect must be 'restore' or 'keep_emby'"
        block["emby"] = {"on_emby_redetect": redetect}
    return block, ""


def mask_global(block: object) -> dict:
    """Return a copy of the global block with the TheIntroDB key replaced by ``****`` when set.

    Args:
        block: The stored (unmasked) global ``markers`` block. A non-dict falls back to
            :data:`DEFAULT_GLOBAL_MARKERS` (its TheIntroDB key is already empty).

    Returns:
        A deep copy safe to send to the client — the input is never mutated.
    """
    source = block if isinstance(block, dict) else DEFAULT_GLOBAL_MARKERS
    out = copy.deepcopy(source)
    for s in out.get("sources") or []:
        if isinstance(s, dict) and s.get("id") == "theintrodb":
            s["api_key"] = SECRET_MASK if s.get("api_key") else ""
    return out


def mask_server(block: object, server_type: str) -> dict:
    """Return a copy of a per-server block with the Plex database node's key replaced by ``****`` when set.

    Args:
        block: The stored (unmasked) ``media_servers[].markers`` block.
        server_type: ``plex``, ``emby`` or ``jellyfin``.

    Returns:
        A deep copy safe to send to the client — the input is never mutated. A block that isn't a dict comes back as
        this server type's defaults (whose key is empty).
    """
    out = copy.deepcopy(block) if isinstance(block, dict) else default_server_markers(server_type)
    plex = out.get("plex")
    agent = plex.get("agent") if isinstance(plex, dict) else None
    # Only a block from before nodes (v24) still holds a key; the node's own record holds it now.
    if isinstance(agent, dict) and "token" in agent:
        agent["token"] = SECRET_MASK if agent.get("token") else ""
    return out


def load_global(raw: object) -> GlobalMarkersSettings:
    """Build typed global settings, falling back to defaults when the stored block is invalid.

    Args:
        raw: The stored ``settings.json["markers"]`` value (any shape — a fresh install has none).

    Returns:
        A :class:`GlobalMarkersSettings`. Falls back to :data:`DEFAULT_GLOBAL_MARKERS` (logged as a
        warning, since a settings.json a previous release wrote should always validate) when
        ``raw`` is a dict that fails validation.
    """
    stored = raw if isinstance(raw, dict) else {}
    # A bad window falls back to Automatic on its own: it must not throw away the sources and switches beside it.
    window, window_err = _normalise_credits_window(stored.get("credits_window"))
    if window_err or window is None:
        logger.warning("Ignoring invalid credits search window ({}); using Automatic instead.", window_err)
        window = dict(DEFAULT_GLOBAL_MARKERS["credits_window"])
    block, err = validate_global({**stored, "credits_window": None}, raw)
    if err or block is None:
        if err:
            logger.warning("Ignoring invalid Intro & Credits settings ({}); using defaults instead.", err)
        block = copy.deepcopy(DEFAULT_GLOBAL_MARKERS)
    return GlobalMarkersSettings(
        detect_intro=block["detect"]["intro"],
        detect_credits=block["detect"]["credits"],
        detect_recap=block["detect"]["recap"],
        sources=tuple(
            SourceSetting(
                s["id"], s["enabled"], s.get("api_key", ""), s.get("share") is True, s.get("share_mode", "sure")
            )
            for s in block["sources"]
        ),
        credits_tv_s=window["tv_s"],
        credits_movie_s=window["movie_s"],
    )


def load_server(raw: object, server_type: str) -> ServerMarkersSettings:
    """Build typed per-server settings, falling back to disabled defaults when invalid.

    Args:
        raw: The stored ``media_servers[].markers`` value (any shape; ``None`` for a server added
            before this field existed).
        server_type: ``plex``, ``emby`` or ``jellyfin``, in any case (settings.json is read as stored).

    Returns:
        A :class:`ServerMarkersSettings`. Falls back to :func:`default_server_markers` — i.e.
        disabled — (logged as a warning when ``raw`` was a dict that failed validation, e.g. a
        Plex block with ``enabled: true`` but no confirmation) when invalid. A Plex server keeps its Plex database node
        even then: the other features that write Plex's database go through it as well.
    """
    server_type = server_type.strip().lower()
    block, err = validate_server(raw, server_type, raw)
    if err or block is None:
        if err:
            logger.warning(
                "Ignoring invalid per-server Intro & Credits settings for a {} server ({}); using disabled defaults.",
                server_type,
                err,
            )
        block = default_server_markers(server_type)
        if server_type == "plex":
            stored_agent = _stored_agent(raw)
            agent_block, _ = _normalise_agent(stored_agent, stored_agent)
            block["plex"]["agent"] = agent_block or default_plex_agent()
    plex = block.get("plex") or {}
    emby = block.get("emby") or {}
    agent = plex.get("agent") or {}
    node_id = agent.get("node_id") or None
    agent_url, agent_token, agent_node_name, agent_node_enabled = "", "", "", True
    if node_id:
        from ..nodes.settings import node_record

        record = node_record(node_id) or {}
        agent_url, agent_token = str(record.get("url") or ""), str(record.get("key") or "")
        agent_node_name = str(record.get("name") or "")
        agent_node_enabled = bool(record.get("enabled", True))
    ids = block["library_ids"]
    return ServerMarkersSettings(
        enabled=block["enabled"],
        library_ids=tuple(ids) if ids is not None else None,
        db_write_confirmed_at=plex.get("db_write_confirmed_at"),
        on_plex_redetect=plex.get("on_plex_redetect", "restore"),
        on_emby_redetect=emby.get("on_emby_redetect", "restore"),
        agent_enabled=bool(agent.get("enabled")),
        agent_url=agent_url,
        agent_token=agent_token,
        agent_node_id=node_id,
        agent_node_name=agent_node_name,
        agent_node_enabled=agent_node_enabled,
    )


def is_sports_library(name: str, kind: str | None) -> bool:
    """Heuristic sports-library check used for the default library selection.

    Args:
        name: The library's display name (checked for a whole-word "sport"/"sports").
        kind: The vendor-reported library kind/type, when one exists (no vendor exposes an actual
            "sports" kind today, but a future one might).

    Returns:
        True if either signal says "sports".
    """
    return bool(_SPORTS_NAME_RE.search(name or "")) or (kind or "").lower() in {"sport", "sports"}


def saved_server_node_id(server_id: str) -> str | None:
    """The Plex database node a saved server uses now (``node_in_use``), or None when it uses none or is gone.

    Args:
        server_id: The server's id.
    """
    from ..web.settings_manager import get_settings_manager

    for entry in get_settings_manager().get("media_servers") or []:
        if isinstance(entry, dict) and str(entry.get("id") or "") == server_id:
            return node_in_use(load_server(entry.get("markers"), str(entry.get("type") or "")))
    return None


def library_allowed(
    server: ServerMarkersSettings, *, library_id: str | None, library_name: str, kind: str | None
) -> bool:
    """Whether markers go to this library on this server.

    ``library_ids=None`` means every library except sports-type ones; an explicit list is taken
    literally (including a deliberate choice to include a sports library). A Plex Photo library never gets markers.

    Args:
        server: The server's typed markers settings.
        library_id: The library's id, or None when unknown.
        library_name: The library's display name (used by the sports-library heuristic).
        kind: The vendor-reported library kind, when one exists.

    Returns:
        True if this library should receive markers.
    """
    # servers.base.PHOTO_LIBRARY_KIND. The Plex database node loads this module without plexapi, which `servers`
    # imports.
    if kind == "photo":
        return False
    if server.library_ids is not None:
        return library_id is not None and library_id in server.library_ids
    return not is_sports_library(library_name, kind)


def get_global_settings() -> GlobalMarkersSettings:
    """Read the global markers settings from the settings manager.

    Returns:
        A :class:`GlobalMarkersSettings` built from the currently-stored ``markers`` block.
    """
    from ..web.settings_manager import get_settings_manager

    return load_global(get_settings_manager().get("markers"))
