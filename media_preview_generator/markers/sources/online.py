"""Shared plumbing for online lookups: the result type, the HTTP session and the paced GET every client uses."""

from __future__ import annotations

import math
import re
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import Enum
from typing import Any, cast

import requests
from loguru import logger

from ...marker_types import Candidate, MarkerType, Source
from .ratelimit import Acquire, SourceLimiter

REQUEST_TIMEOUT_S = 15
# IMDb title ids have at least 7 digits; IntroDB.app and SkipDB answer a malformed id with a 400. TheIntroDB also
# refuses more than 8, so theintrodb.py has its own pattern.
_IMDB_RE = re.compile(r"tt\d{7,}")
_INVALID_JSON = object()
# The ``code`` of a 429 that says the account's daily lookups are used up, not that requests came too fast.
DAILY_LIMIT_CODE = "usage_limit_exceeded"
_session: requests.Session | None = None
_session_lock = threading.Lock()


class Refusal(Enum):
    """Why an ``unavailable`` lookup got no answer, where a caller has to act on it."""

    BUDGET = "budget"  # no daily lookups left for this request, by the limiter's count or the source's own 429
    BLOCKED = "blocked"  # the limiter allows no request yet
    CANCELLED = "cancelled"  # the job was cancelled while waiting for a slot
    RATE_LIMITED = "rate_limited"  # HTTP 429 that isn't the daily limit
    KEY_REFUSED = "key_refused"  # the source refused the API key, requires one, or the key can't be sent
    ACCOUNT_LOCKED = "account_locked"  # HTTP 403 for the key
    DIFFERENT_ITEM = "different_item"  # the answer is for another title than the one asked


_LIMITER_REFUSALS = {
    Acquire.BUDGET_EXHAUSTED: Refusal.BUDGET,
    Acquire.BLOCKED: Refusal.BLOCKED,
    Acquire.CANCELLED: Refusal.CANCELLED,
}


@dataclass(frozen=True)
class LookupResult:
    """Outcome of one online lookup.

    ``ok``/``no_data`` are stored as evidence; ``unavailable``/``not_applicable`` are not (tried again next run).
    ``detail`` is shown to users and logged, so it never carries a response body, URL or API key. It is wording only:
    callers act on ``reason``.
    """

    status: str
    candidates: tuple[Candidate, ...] = ()
    detail: str = ""
    # Types whose array held any row at all (a "no segment" 0/0 row too), as opposed to ``candidates``, the usable ones.
    present: frozenset[MarkerType] = frozenset()
    # Types whose array held only "no segment" rows (0/0, both null, credits or a preview starting at 0).
    marked_none: frozenset[MarkerType] = frozenset()
    # The ``code`` of a JSON 404 (``episode_not_found``, ``media_not_found``, ...), empty when it had none.
    code: str = ""
    reason: Refusal | None = None


def http_session() -> requests.Session:
    """Shared session with an identifying User-Agent (no credentials; keys go per request).

    Returns:
        The process-wide session.
    """
    global _session
    with _session_lock:
        if _session is None:
            from ... import __version__

            _session = requests.Session()
            _session.headers["User-Agent"] = (
                f"MediaPreviewGenerator/{__version__} (+https://github.com/stevezau/media_preview_generator)"
            )
        return _session


def valid_imdb(value: str | None) -> bool:
    """Whether ``value`` is a usable IMDb title id (``tt`` + 7 or more digits)."""
    return value is not None and _IMDB_RE.fullmatch(value) is not None


def _finite(value: object) -> float | None:
    """A finite JSON number as a float, or None for anything else (null, strings, booleans, NaN, infinities).

    JSON integers have no size limit: one too large for a float raises OverflowError on conversion and counts as
    not finite, like an infinity.
    """
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def ms_value(value: object) -> int | None:
    """A JSON millisecond offset as a non-negative int, or None for anything else (null, strings, booleans, NaN,
    infinities)."""
    number = _finite(value)
    if number is None or number < 0:
        return None
    return int(round(cast(int | float, value)))


def confidence_value(value: object) -> float:
    """A source-reported confidence clamped to 0-1; missing, non-numeric or not finite counts as the default 1.0."""
    number = _finite(value)
    return 1.0 if number is None else min(1.0, max(0.0, number))


@dataclass(frozen=True)
class PacedFailure:
    """A request with no answer to read: ``detail`` says why; ``acquired`` is the limiter's refusal, if any, or
    ``BUDGET_EXHAUSTED`` when the source answered that the daily lookups are used up."""

    detail: str
    acquired: Acquire | None = None


@dataclass(frozen=True)
class PostResponse:
    """The answer to a POST: its status and the JSON object it carried (empty when it carried none)."""

    status: int
    body: dict[str, Any]


def _paced_request(
    label: str,
    limiter: SourceLimiter,
    *,
    priority: int,
    cancel_check: Callable[[], bool] | None,
    what: str,
    send: Callable[[dict[str, str]], requests.Response],
    headers: Mapping[str, str] | None,
) -> requests.Response | PacedFailure:
    """Take a slot, send one request and record the outcome on the limiter; shared by the paced GET and POST."""
    acquired = limiter.acquire(priority=priority, cancel_check=cancel_check)
    if acquired is not Acquire.ALLOWED:
        return PacedFailure(f"{label} {acquired.value}", acquired)
    request_headers = {"Accept": "application/json", **(headers or {})}
    try:
        resp = send(request_headers)
    except ValueError as exc:
        # Raised before anything reaches the server: a header http.client can't encode (UnicodeEncodeError), or
        # requests' InvalidHeader/InvalidURL (both also ValueError). Not a network failure, so the slot is given back
        # and the circuit is left alone. Only the type is kept: the message or traceback can quote the header.
        limiter.refund()
        logger.debug("{} {} could not be sent: {}", label, what, type(exc).__name__)
        return PacedFailure(f"{label} request could not be sent: {type(exc).__name__}")
    except requests.RequestException as exc:
        limiter.record(None, None)
        logger.debug("{} {} failed: {}", label, what, type(exc).__name__)
        return PacedFailure(f"{label} network error: {type(exc).__name__}")
    limiter.record(resp.status_code, resp.headers)
    logger.debug("{} {} → HTTP {}", label, what, resp.status_code)
    if resp.status_code == 429 and _error_code(resp) == DAILY_LIMIT_CODE:
        # The source says so before its limiter's count does. One title's own cap has another code.
        limiter.mark_exhausted(retry_after_s=_retry_after_s(resp))
        return PacedFailure(f"{label} {Acquire.BUDGET_EXHAUSTED.value}", Acquire.BUDGET_EXHAUSTED)
    return resp


def _error_code(resp: requests.Response) -> str:
    """The ``code`` of an answer's JSON object; empty when it has none."""
    try:
        body = resp.json()
    except ValueError:
        return ""
    code = body.get("code") if isinstance(body, dict) else None
    return code if isinstance(code, str) else ""


def _retry_after_s(resp: requests.Response) -> float | None:
    try:
        return float(resp.headers.get("Retry-After", ""))
    except ValueError:
        return None


def paced_post_json(
    label: str,
    url: str,
    *,
    limiter: SourceLimiter,
    session: requests.Session,
    body: Mapping[str, Any],
    priority: int,
    cancel_check: Callable[[], bool] | None,
    headers: Mapping[str, str] | None = None,
) -> PostResponse | PacedFailure:
    """POST one JSON body through the source's limiter.

    Args:
        label: Source name for details and logs.
        url: Endpoint.
        limiter: The source's limiter; every response (and network error) is recorded on it.
        session: HTTP session.
        body: The JSON body (never logged).
        priority: Job priority for the limiter.
        cancel_check: Polled while waiting for a slot.
        headers: Extra request headers (may hold the Authorization header; never logged).

    Returns:
        The status and decoded JSON object of whatever answered, or the failure when nothing did.
    """
    sent = _paced_request(
        label,
        limiter,
        priority=priority,
        cancel_check=cancel_check,
        what=url.rsplit("/", 1)[-1],
        send=lambda request_headers: session.post(url, json=body, headers=request_headers, timeout=REQUEST_TIMEOUT_S),
        headers=headers,
    )
    if isinstance(sent, PacedFailure):
        return sent
    try:
        data = sent.json()
    except ValueError:
        data = None
    return PostResponse(sent.status_code, data if isinstance(data, dict) else {})


def paced_get_json(
    label: str,
    url: str,
    *,
    limiter: SourceLimiter,
    session: requests.Session,
    params: Mapping[str, Any],
    priority: int,
    cancel_check: Callable[[], bool] | None,
    headers: Mapping[str, str] | None = None,
    auth_refused: str = "",
    rejects: tuple[int, ...] = (),
) -> dict[str, Any] | LookupResult:
    """GET one JSON object through the source's limiter.

    Args:
        label: Source name for details and logs.
        url: Endpoint.
        limiter: The source's limiter; every response (and network error) is recorded on it.
        session: HTTP session.
        params: Query parameters (never secrets).
        priority: Job priority for the limiter.
        cancel_check: Polled while waiting for a slot.
        headers: Extra request headers (may hold the Authorization header; never logged).
        auth_refused: Detail for 401/403 (the status is appended); empty treats them like any other error status.
        rejects: Statuses that mean the request itself is wrong (400, 422): the lookup is ``not_applicable`` with the
            answer's short error text, instead of ``unavailable`` (which is tried again).

    Returns:
        The decoded JSON object on HTTP 200, otherwise the LookupResult to return (a JSON-object 404 → ``no_data``).
    """
    sent = _paced_request(
        label,
        limiter,
        priority=priority,
        cancel_check=cancel_check,
        what=f"lookup {dict(params)}",
        send=lambda request_headers: session.get(
            url, params=params, headers=request_headers, timeout=REQUEST_TIMEOUT_S
        ),
        headers=headers,
    )
    if isinstance(sent, PacedFailure):
        reason = None if sent.acquired is None else _LIMITER_REFUSALS[sent.acquired]
        return LookupResult("unavailable", detail=sent.detail, reason=reason)
    resp = sent
    if resp.status_code in (401, 403) and auth_refused:
        reason = Refusal.ACCOUNT_LOCKED if resp.status_code == 403 else Refusal.KEY_REFUSED
        return LookupResult("unavailable", detail=f"{auth_refused} (HTTP {resp.status_code})", reason=reason)
    if resp.status_code in rejects:
        return LookupResult("not_applicable", detail=_rejection(label, resp))
    if resp.status_code not in (200, 404):
        reason = Refusal.RATE_LIMITED if resp.status_code == 429 else None
        return LookupResult("unavailable", detail=f"{label} HTTP {resp.status_code}", reason=reason)
    try:
        body = resp.json()
    except ValueError:
        body = _INVALID_JSON
    if resp.status_code == 404:
        # The APIs answer "not found" with a JSON object; an HTML page is a proxy or a moved endpoint, not an answer.
        if isinstance(body, dict):
            answered = body.get("code")
            return LookupResult("no_data", code=answered if isinstance(answered, str) else "")
        return LookupResult("unavailable", detail=f"{label} HTTP 404")
    if body is _INVALID_JSON:
        return LookupResult("unavailable", detail=f"{label} returned invalid JSON")
    if not isinstance(body, dict):
        return LookupResult("unavailable", detail=f"{label} returned an unexpected response")
    return body


def _rejection(label: str, resp: requests.Response) -> str:
    """A short, one-line reason from a rejected request's JSON error, else ``<label> HTTP n``."""
    try:
        body = resp.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        for key in ("error", "message"):
            value = body.get(key)
            if isinstance(value, str) and value.strip():
                return " ".join(value.split())[:120]
    return f"{label} HTTP {resp.status_code}"


def spans_from(
    segments: Mapping[str, Any],
    keys: tuple[tuple[str, MarkerType], ...],
    source: Source,
    accept: Callable[[dict[str, Any]], bool] | None = None,
) -> list[Candidate]:
    """The candidates of an answer that holds one ``{start_ms, end_ms, confidence}`` object per segment key.

    A row missing either end, or ending at or before its start (a 0/0 "confirmed none" too), is dropped.

    Args:
        segments: The answer's object, keyed by the source's segment names.
        keys: ``(segment name, marker type)`` for each segment the source has.
        source: The source the candidates come from.
        accept: Whether a row is used at all; None uses every row.

    Returns:
        The candidates, in the order of ``keys``.
    """
    candidates = []
    for key, mtype in keys:
        seg = segments.get(key)
        if not isinstance(seg, dict) or (accept is not None and not accept(seg)):
            continue
        start, end = ms_value(seg.get("start_ms")), ms_value(seg.get("end_ms"))
        if start is None or end is None or end <= start:
            continue
        candidates.append(Candidate(mtype, start, end, source, confidence_value(seg.get("confidence"))))
    return candidates


def result_from(
    candidates: list[Candidate],
    present: frozenset[MarkerType] = frozenset(),
    marked_none: frozenset[MarkerType] = frozenset(),
) -> LookupResult:
    """``ok`` with the candidates, or ``no_data`` when the answer held nothing usable; the sets ride on both."""
    if candidates:
        return LookupResult("ok", tuple(candidates), present=present, marked_none=marked_none)
    return LookupResult("no_data", present=present, marked_none=marked_none)
