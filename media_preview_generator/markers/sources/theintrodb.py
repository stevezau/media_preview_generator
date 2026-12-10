"""TheIntroDB v4 client. The user key is optional; failures must degrade gracefully.

``GET /v4/media?tmdb_id|tvdb_id|imdb_id&season&episode&duration_ms``: answers are keyed by ``tvdb_id`` (no ``tmdb_id``
in the body); each segment type is an array (several entries are normal); ``start_ms: null`` means the start of the file and ``end_ms: null`` the end of the file. The API returns
its closest stored version for ``duration_ms`` and never rejects a different cut (measured: the same body
for 1444574 ms and 2400000 ms), so its answers only count as agreement, never alone. A lookup
without the file's duration is still never sent.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any

import requests
from loguru import logger

from ..models import Candidate, MarkerType, MediaIds, Source
from .online import LookupResult, confidence_value, http_session, ms_value, paced_get_json, result_from, valid_imdb
from .ratelimit import SourceLimiter, get_limiter

API_ROOT = "https://api.theintrodb.org/v4"
BASE_URL = f"{API_ROOT}/media"
_LABEL = "TheIntroDB"
# Bump when parsing changes what a stored answer would hold, so files are asked again.
PARSER_VERSION = 1
_SEGMENT_KEYS = (
    ("intro", MarkerType.INTRO),
    ("recap", MarkerType.RECAP),
    ("credits", MarkerType.CREDITS),
    ("preview", MarkerType.PREVIEW),
)
_API_TYPES = {"movie": "movie", "episode": "tv"}
# How a lookup's ``unavailable`` detail starts when TheIntroDB refused the key (or its lack of one) or the key can't be
# sent: every lookup of the job then fails the same way (``is_key_refusal``). ``paced_get_json`` appends " (HTTP n)".
_KEY_REJECTED = f"{_LABEL} rejected the API key"
_KEY_REQUIRED = f"{_LABEL} requires an API key"
_KEY_INVALID = f"{_LABEL} API key contains invalid characters"
_DIFFERENT_ITEM = f"{_LABEL} answered for a different item"


def sendable_api_key(key: str) -> bool:
    """Whether a (stripped) key can go in the Authorization header: printable ASCII with no whitespace.

    A pasted zero-width space or curly quote would make http.client raise with the header (the key) in the traceback,
    so such a key is never put in a header; Settings refuses it before it is saved.

    Args:
        key: The key, surrounding whitespace already stripped.

    Returns:
        True when the client would send it.
    """
    return key.isascii() and key.isprintable() and not any(ch.isspace() for ch in key)


def is_key_refusal(detail: str) -> bool:
    """Whether an ``unavailable`` lookup's detail says TheIntroDB refused the API key, requires one, or the key can't
    be sent, so every lookup of the job fails the same way until the key is changed in Settings.

    Args:
        detail: A ``LookupResult.detail``.

    Returns:
        True for a key refusal.
    """
    return detail.startswith((_KEY_REJECTED, _KEY_REQUIRED, _KEY_INVALID))


def is_different_item(detail: str) -> bool:
    """Whether an ``unavailable`` lookup's detail says TheIntroDB answered for another title than the one asked."""
    return detail == _DIFFERENT_ITEM


class TheIntroDbClient:
    """Looks up segments by tmdb/tvdb/imdb id (+ season/episode) and the file's duration."""

    def __init__(
        self,
        api_key: str = "",
        *,
        limiter: SourceLimiter | None = None,
        session: requests.Session | None = None,
    ) -> None:
        """Create a client.

        Args:
            api_key: The user's own TheIntroDB key (optional; sent only as a Bearer header). Surrounding whitespace is
                stripped; a key with any other non-printable-ASCII character is refused at lookup time.
            limiter: Pacing limiter (default: the shared ``theintrodb`` one).
            session: HTTP session (default: the shared one).
        """
        key = (api_key or "").strip()
        self._key_invalid = not sendable_api_key(key)
        self._api_key = "" if self._key_invalid else key
        self._limiter = limiter if limiter is not None else get_limiter("theintrodb")
        self._session = session if session is not None else http_session()
        # A job's checking threads share one client; the key warning is logged once per client (per job).
        self._key_warned = False
        self._warn_lock = threading.Lock()

    def _warn_key(self, detail: str) -> None:
        """Log a key problem once: every lookup of the job would otherwise fail the same way at DEBUG only."""
        with self._warn_lock:
            if self._key_warned:
                return
            self._key_warned = True
        logger.warning("{}: its lookups give no answers until the key is fixed in Settings → Intro & Credits", detail)

    def lookup(
        self,
        ids: MediaIds,
        *,
        duration_ms: int | None,
        priority: int,
        cancel_check: Callable[[], bool] | None = None,
        details: bool = False,
    ) -> LookupResult:
        """Query TheIntroDB for one movie or episode.

        Args:
            ids: External ids (episodes carry the show's ids).
            duration_ms: Duration of this file; required.
            priority: Job priority for the limiter.
            cancel_check: Polled while waiting for a request slot.
            details: Ask for the full segment records (``details=true``).

        Returns:
            The lookup outcome; ``not_applicable`` without a usable id, season/episode or duration.
        """
        params = _params(ids, duration_ms)
        if isinstance(params, LookupResult):
            return params
        if self._key_invalid:
            refused = LookupResult("unavailable", detail=_KEY_INVALID)
            self._warn_key(refused.detail)
            return refused
        if details:
            params["details"] = "true"
        headers = {"Authorization": f"Bearer {self._api_key}"} if self._api_key else {}
        auth_refused = _KEY_REJECTED if self._api_key else _KEY_REQUIRED
        body = paced_get_json(
            _LABEL,
            BASE_URL,
            limiter=self._limiter,
            session=self._session,
            params=params,
            priority=priority,
            cancel_check=cancel_check,
            headers=headers,
            auth_refused=auth_refused,
        )
        if isinstance(body, LookupResult):
            if body.detail.startswith(auth_refused):
                self._warn_key(body.detail)
            return body
        if not _has_echo_fields(body, ids):
            return LookupResult("unavailable", detail=f"{_LABEL} returned an unexpected response")
        if not _answer_matches(body, ids, params):
            return LookupResult("unavailable", detail=_DIFFERENT_ITEM)
        return result_from(_candidates(body))


def series_key(ids: MediaIds) -> str | None:
    """The series id an episode lookup is sent with, picked as ``_params`` picks it (e.g. ``tmdb:12345``).

    Args:
        ids: The episode's ids (they carry the show's).

    Returns:
        None for anything but an episode with an id TheIntroDB takes.
    """
    if not ids.is_episode:
        return None
    if ids.tmdb:
        return f"tmdb:{ids.tmdb}"
    if ids.tvdb:
        return f"tvdb:{ids.tvdb}"
    if valid_imdb(ids.imdb):
        return f"imdb:{ids.imdb}"
    return None


def id_param(ids: MediaIds) -> tuple[str, str] | None:
    """The id TheIntroDB is asked with: tmdb, then tvdb (episodes only), then imdb.

    Args:
        ids: The movie's or episode's ids.

    Returns:
        ``(parameter name, value)``, or None when no usable id is known.
    """
    if ids.tmdb:
        return "tmdb_id", ids.tmdb
    if ids.is_episode and ids.tvdb:  # tvdb ids are a separate id space for movies
        return "tvdb_id", ids.tvdb
    if ids.imdb and valid_imdb(ids.imdb):
        return "imdb_id", ids.imdb
    return None


def _params(ids: MediaIds, duration_ms: int | None) -> dict[str, object] | LookupResult:
    if ids.kind not in _API_TYPES:
        return LookupResult("not_applicable", detail=f"{_LABEL} needs a movie or a TV episode")
    if not duration_ms or duration_ms <= 0:
        return LookupResult("not_applicable", detail=f"{_LABEL} needs the file duration")
    params: dict[str, object] = {}
    id_pair = id_param(ids)
    if id_pair is None:
        return LookupResult("not_applicable", detail=f"{_LABEL} needs a tmdb, tvdb or imdb id")
    params[id_pair[0]] = id_pair[1]
    if ids.is_episode:
        if ids.season is None or ids.episode is None or ids.season < 1 or ids.episode < 1:
            return LookupResult("not_applicable", detail=f"{_LABEL} needs season and episode numbers from 1")
        params["season"] = ids.season
        params["episode"] = ids.episode
    params["duration_ms"] = int(duration_ms)
    return params


def _has_echo_fields(body: dict[str, Any], ids: MediaIds) -> bool:
    """Every real answer names its ``type`` (and ``season``/``episode`` for TV); ``{}`` or an error object is no answer.

    Treating such a body as ``no_data`` would hide the item for 14 days.
    """
    if body.get("type") is None:
        return False
    return not ids.is_episode or (body.get("season") is not None and body.get("episode") is not None)


def _answer_matches(body: dict[str, Any], ids: MediaIds, params: dict[str, object]) -> bool:
    """The answer's echoed type/ids agree with the request (``tvdb_id`` only when we sent one).

    TMDB movie and TV ids are separate number spaces (the same number can name a movie and a show), so a type or id
    mismatch means the times belong to another title. A tmdb or imdb lookup's ``tvdb_id`` is the API's own resolution,
    which the server's tvdb id may not match, so it isn't compared.
    """
    if body["type"] != _API_TYPES[ids.kind]:
        return False
    if "tvdb_id" in params and body.get("tvdb_id") is not None and str(body["tvdb_id"]) != str(params["tvdb_id"]):
        return False
    if ids.is_episode:
        for key in ("season", "episode"):
            if body[key] != params[key]:
                return False
    return True


def _candidates(body: dict[str, Any]) -> list[Candidate]:
    candidates = []
    for key, mtype in _SEGMENT_KEYS:
        segments = body.get(key)
        if not isinstance(segments, list):
            continue
        for seg in segments:
            if not isinstance(seg, dict):
                continue
            raw_start, raw_end = seg.get("start_ms"), seg.get("end_ms")
            if raw_start is None and raw_end is None:
                continue  # "the whole file" is never a skip marker
            start = 0 if raw_start is None else ms_value(raw_start)
            end = None if raw_end is None else ms_value(raw_end)
            if start is None or (raw_end is not None and end is None):
                continue
            if end is not None and end <= start:
                continue
            candidates.append(Candidate(mtype, start, end, Source.THEINTRODB, confidence_value(seg.get("confidence"))))
    return candidates
