"""The identity of an audio file as analysed, so results from bytes that have since changed are refused."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, NamedTuple

from ..markers.publishers.base import PublishError


class SourceChangedError(PublishError):
    """The analyzed source no longer matches Plex; retry from a fresh snapshot."""


class SourceFingerprint(NamedTuple):
    """Local source identity, including replacement and in-place modification."""

    path: str
    device: int
    inode: int
    size: int
    modified_ns: int
    changed_ns: int

    @classmethod
    def read(cls, path: str) -> SourceFingerprint:
        """Capture the file before analysis; missing/inaccessible files remain retryable."""
        # Here, not at module scope: output/ pulls in the app's server layer, and a Plex database node imports this
        # module for its writes without ever reading a source file.
        from ..output.plex_hash import get_source_fingerprint

        try:
            fingerprint = get_source_fingerprint(path)
        except OSError as exc:
            raise SourceChangedError(
                "The audio source disappeared or became inaccessible; retry after Plex scans it"
            ) from exc
        return cls(path, *fingerprint)

    def matches(self, other: Sequence[Any] | None) -> bool:
        """Whether ``other``, a fingerprint taken during this run, is this same path's unchanged file.

        Args:
            other: The fingerprint to compare, or None.

        Returns:
            True for the same path and, by ``plex_hash.same_source``, the same file content.
        """
        from ..output.plex_hash import same_source

        return (
            isinstance(other, tuple | list)
            and bool(other)
            and other[0] == self.path
            and same_source(self[1:], other[1:])
        )

    def matches_recorded(self, recorded: Sequence[Any] | None) -> bool:
        """Whether a fingerprint saved by an earlier run, as a JSON list, still describes this file.

        Args:
            recorded: The saved fingerprint, or None.

        Returns:
            True for the same path and, by ``plex_hash.same_recorded_source``, the same size and modification time.
        """
        from ..output.plex_hash import same_recorded_source

        return (
            isinstance(recorded, tuple | list)
            and bool(recorded)
            and recorded[0] == self.path
            and same_recorded_source(recorded[1:], self[1:])
        )

    def verify(self) -> None:
        """Refuse results computed from bytes that have changed."""
        if not self.read(self.path).matches(self):
            raise SourceChangedError("The audio source changed during analysis; retry after Plex scans it")
