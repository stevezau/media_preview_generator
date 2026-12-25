"""Requests to one Jellyfin server without piling up on it: silence, repeated timeouts and full-refresh limits."""

from __future__ import annotations

import threading
import time
from typing import Any

import requests
from loguru import logger

from ..utils import redact_secrets
from ._embyish_health import EmbyishHealthClient
from .base import (
    NO_ANSWER_ERRORS,
    ServerConfig,
    ServerNoAnswerError,
)

# Floor on how often a single Jellyfin server may receive a full
# /Library/Refresh nudge. Without it, a webhook burst (e.g. Sonarr
# importing a season pack) would trigger one full library scan per
# file — pinning the Jellyfin process for minutes. 60s comfortably
# covers the typical Jellyfin scan cadence and keeps the publisher
# retry-loop responsive. Process-wide: server objects are rebuilt per
# job, and a season pack is one job per file. Keyed by server URL; the
# value is when the request that started the window was sent.
_JELLYFIN_FULL_REFRESH_COOLDOWN_S = 60.0
_full_refresh_lock = threading.Lock()
_full_refresh_sent_at: dict[str, float] = {}
_monotonic = time.monotonic
# No answer is remembered only as long as a ping can take: a hung server then holds a job up at most half the time,
# and one that comes back is seen within seconds.
_UNANSWERED_TTL_S = 10.0
# A server that accepts connections and never answers costs a full timeout per request, on threads all jobs share. After
# this many timed out in a row it isn't asked about files for this long, which is no longer than the shortest wait
# before a retry. Process-wide, as above. Keyed by server URL: (timed out in a row, when the last one did, why).
_HUNG_AFTER_TIMEOUTS = 2
_HUNG_PAUSE_S = 30.0
_timeouts_lock = threading.Lock()
_timeouts: dict[str, tuple[int, float, str]] = {}


def _claim_full_refresh(key: str) -> float | None:
    """Take the one full refresh ``key`` gets per cooldown window.

    Returns:
        When the claim was taken (what :func:`_release_full_refresh` gives back); None when a refresh was sent (or is
        being sent) in the window.
    """
    now = _monotonic()
    with _full_refresh_lock:
        sent = _full_refresh_sent_at.get(key)
        if sent is not None and now - sent < _JELLYFIN_FULL_REFRESH_COOLDOWN_S:
            return None
        _full_refresh_sent_at[key] = now
        return now


def _release_full_refresh(key: str, claimed_at: float) -> None:
    """Give back a claim whose request failed, so the next caller sends one.

    Only the caller's own: a request that fails after its window has passed must not take a newer request's claim.
    """
    with _full_refresh_lock:
        if _full_refresh_sent_at.get(key) == claimed_at:
            del _full_refresh_sent_at[key]


class JellyfinConnection(EmbyishHealthClient):
    """What every part of :class:`JellyfinServer` needs to talk to its server."""

    def __init__(self, config: ServerConfig) -> None:
        super().__init__(config, default_name="Jellyfin")
        # The last definite answer about the Media Preview Bridge plugin; None until the server has given one. Read
        # it through ``plugin_installed``.
        self._media_preview_bridge_installed: bool | None = None
        # When a ping, lookup or refresh last got no usable answer, and why.
        self._no_answer: tuple[float, str] | None = None
        # Jellyfin's off-media trickplay folder relative to the config root
        # (e.g. ``data/trickplay``), reported by the plugin's ``Ping``.
        # ``None`` until probed; the off-media adapter falls back to its
        # built-in default. See :meth:`check_plugin_installed`.
        self._offmedia_trickplay_root: str | None = None

    def _off_media(self) -> bool:
        """Whether this server is configured to publish off the media drive.

        Driven by ``output.save_with_media`` (default ``True`` = today's
        media-adjacent layout). When ``False``, trickplay tiles land in
        Jellyfin's data folder and the recommended library options, plugin
        requirement and readiness checks all flip accordingly.
        """
        return not bool((self._config.output or {}).get("save_with_media", True))

    def _request(self, method: str, path: str, **kwargs: Any) -> requests.Response:
        key = (self._config.url or "").rstrip("/")
        try:
            response = super()._request(method, path, **kwargs)
        except requests.Timeout as exc:
            with _timeouts_lock:
                count = _timeouts[key][0] if key in _timeouts else 0
                _timeouts[key] = (count + 1, _monotonic(), redact_secrets(f"{type(exc).__name__}: {exc}")[:200])
            raise
        with _timeouts_lock:
            _timeouts.pop(key, None)
        return response

    def _hung(self) -> str | None:
        """Why the server isn't being asked about files just now: its last requests all timed out; else None."""
        last = _timeouts.get((self._config.url or "").rstrip("/"))
        if last is not None and last[0] >= _HUNG_AFTER_TIMEOUTS and _monotonic() - last[1] < _HUNG_PAUSE_S:
            return last[2]
        return None

    def _silent_lately(self) -> str | None:
        """Why no request is worth sending: the server is hung, or the last request got no answer a moment ago."""
        if hung := self._hung():
            return hung
        # Read once: every worker shares this object, and another one may forget the silence at any moment.
        last = self._no_answer
        if last is not None and _monotonic() - last[0] < _UNANSWERED_TTL_S:
            return last[1]
        return None

    def forget_silence(self) -> None:
        self._no_answer = None

    def _request_unless_silent(self, method: str, path: str, **kwargs: Any) -> requests.Response:
        """``_request`` for the calls made once per file, so a silent server isn't waited out for each of them.

        Raises:
            ServerNoAnswerError: No HTTP answer, now or a moment ago. In the latter case nothing was sent.
        """
        if silent := self._silent_lately():
            raise ServerNoAnswerError(silent)
        try:
            return self._request(method, path, **kwargs)
        except NO_ANSWER_ERRORS as exc:
            error = redact_secrets(f"{type(exc).__name__}: {exc}")
            self._remember_no_answer(error[:200])
            raise ServerNoAnswerError(error) from exc

    def _maybe_trigger_full_refresh(self, reason: str) -> bool:
        """Last-resort rate-limited full ``/Library/Refresh``.

        Without rate-limiting, a webhook burst (Sonarr season-pack
        import) would trigger one full library scan per file — pins
        Jellyfin for minutes and outpaces what a real scan can cover.
        At most one is sent per server per ``_JELLYFIN_FULL_REFRESH_COOLDOWN_S``,
        across every caller in the process; a request that fails doesn't count.

        Args:
            reason: What failed, for the log.

        Returns:
            True when a full refresh was requested, now or inside the cooldown.
        """
        throttle_key = (self._config.url or "").rstrip("/")
        claimed_at = _claim_full_refresh(throttle_key)
        if claimed_at is None:
            logger.debug(
                "Jellyfin /Library/Refresh suppressed for {!r}: requested less than {:.0f}s ago",
                self.name,
                _JELLYFIN_FULL_REFRESH_COOLDOWN_S,
            )
            return True
        try:
            response = self._request("POST", "/Library/Refresh")
            response.raise_for_status()
            logger.info("[{}] Triggered full library refresh ({})", self.name, reason)
        except Exception as exc:
            _release_full_refresh(throttle_key, claimed_at)
            logger.debug("[{}] Jellyfin /Library/Refresh failed: {}", self.name, exc)
            return False
        return True

    def _remember_no_answer(self, error: str) -> dict[str, Any]:
        self._no_answer = (_monotonic(), error)
        return self._unknown_plugin(error)

    @staticmethod
    def _unknown_plugin(error: str) -> dict[str, Any]:
        return {"installed": False, "version": "", "error": error, "unknown": True}
