"""Reuse a server's answer to a question asked far more often than the answer changes."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Generic, TypeVar

T = TypeVar("T")


@dataclass
class _Entry(Generic[T]):
    """What is known for one key."""

    # Held while the server is asked, so callers that miss together send one request between them.
    asking: threading.Lock = field(default_factory=threading.Lock)
    answer: T | None = None
    answered_at: float = 0.0
    failed_at: float | None = None

    def answer_within(self, seconds: float, now: float) -> T | None:
        """The last answer when it is younger than ``seconds``, else None."""
        return self.answer if self.answer is not None and now - self.answered_at < seconds else None


class AnswerCache(Generic[T]):
    """The last answer per key (a server or catalog URL), each reused for a while.

    None is never an answer: it stands for a question the server couldn't answer.
    """

    def __init__(
        self,
        ttl_s: float,
        *,
        failure_ttl_s: float = 0.0,
        keep_on_failure_s: float = 0.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Create an empty cache.

        Args:
            ttl_s: How long an answer is reused.
            failure_ttl_s: How long after a failed read the server isn't asked again.
            keep_on_failure_s: The age up to which the last answer still stands in for a failed read.
            clock: Monotonic seconds.
        """
        self._ttl_s = ttl_s
        self._failure_ttl_s = failure_ttl_s
        self._keep_on_failure_s = keep_on_failure_s
        self._clock = clock
        self._guard = threading.Lock()
        self._entries: dict[str, _Entry[T]] = {}

    def get(self, key: str, read: Callable[[], T | None]) -> T | None:
        """The answer for ``key``, asking the server only when no recent one is known.

        Args:
            key: Whose answer.
            read: Asks the server; returns None when it couldn't be read.

        Returns:
            The answer, or None when it couldn't be read and no usable earlier one is known.
        """
        with self._guard:
            entry = self._entries.setdefault(key, _Entry())
        with entry.asking:
            with self._guard:
                now = self._clock()
                recent = entry.answer_within(self._ttl_s, now)
                if recent is not None:
                    return recent
                if entry.failed_at is not None and now - entry.failed_at < self._failure_ttl_s:
                    return entry.answer_within(self._keep_on_failure_s, now)
            answer = read()
            with self._guard:
                now = self._clock()
                if answer is None:
                    entry.failed_at = now
                    return entry.answer_within(self._keep_on_failure_s, now)
                entry.answer, entry.answered_at, entry.failed_at = answer, now, None
                return answer

    def put(self, key: str, answer: T) -> None:
        """Keep an answer that was read without this cache.

        Args:
            key: Whose answer.
            answer: The answer.
        """
        with self._guard:
            entry = self._entries.setdefault(key, _Entry())
            entry.answer, entry.answered_at, entry.failed_at = answer, self._clock(), None

    def forget(self, key: str) -> None:
        """Ask the server next time, because something here just changed its answer.

        A read already under way answers for before the change; it finishes into the entry dropped here, so its answer
        isn't kept.

        Args:
            key: Whose answer.
        """
        with self._guard:
            self._entries.pop(key, None)

    def clear(self) -> None:
        """Forget every key."""
        with self._guard:
            self._entries.clear()
