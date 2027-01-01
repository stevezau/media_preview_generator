"""Data shapes for the library health check."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from functools import lru_cache
from typing import Any, TypeVar

from loguru import logger

from ..utils import redact_secrets

# A reason is one note under a cell, and an exception's text can run to pages.
REASON_MAX_CHARS = 200


def error_reason(error: object) -> str:
    """An error as a reason to store and show: secrets masked (a server URL can hold a password), then cut."""
    # Masked before the cut: cutting first can split a secret so that it is no longer recognised.
    return redact_secrets(str(error))[:REASON_MAX_CHARS]


class CheckCancelled(Exception):
    """Raised inside a running check when the user cancels it."""


class Feature(str, Enum):
    """The things a library can be checked for."""

    PREVIEWS = "previews"
    CHAPTERS = "chapters"
    LOUDNESS = "loudness"
    INTRO = "intro"
    CREDITS = "credits"
    VOICE = "voice"


class CellState(str, Enum):
    """What a library/feature cell shows."""

    COUNTED = "counted"
    OFF = "off"
    NOT_APPLICABLE = "not_applicable"
    UNAVAILABLE = "unavailable"
    ERROR = "error"


_Named = TypeVar("_Named", Feature, CellState)


@lru_cache
def _log_unknown(kind: str, value: str) -> None:
    logger.debug("Library Health: ignoring a stored {} this version doesn't have: {!r}", kind, value)


def known_value(enum: type[_Named], value: str) -> _Named | None:
    """``value`` as a member of ``enum``, or None for one a newer release stored and this one doesn't have."""
    try:
        return enum(value)
    except ValueError:
        _log_unknown(enum.__name__, value)
        return None


@dataclass
class Cell:
    """One library/feature result: counts when counted, otherwise a state with a reason."""

    state: CellState
    total: int = 0
    done: int = 0
    nothing_found: int = 0
    not_showing: int = 0  # Plex previews only
    waiting: int = 0  # Plex previews only: made, and Plex hasn't read them yet
    cant_do: int = 0  # files a job can't do as they are now: unreadable, or refused by the chapter step
    older: int = 0  # of done and nothing_found: results an earlier version made (intro and credits only)
    not_covered: int = 0  # files no saved library folder holds, which the feature's job therefore skips
    not_covered_folders: tuple[str, ...] = ()  # where they are, at most three folders
    not_covered_more_folders: bool = False  # they are in more folders than those
    reason: str = ""  # shown for OFF / NOT_APPLICABLE / UNAVAILABLE / ERROR

    @property
    def todo(self) -> int:
        """Files still to do: not done, not searched with nothing found, not impossible and not skipped by the job."""
        return max(self.total - self.done - self.nothing_found - self.cant_do - self.not_covered, 0)

    def to_dict(self) -> dict[str, Any]:
        """JSON-ready form, including the computed ``todo``."""
        return {
            "state": self.state.value,
            "total": self.total,
            "done": self.done,
            "nothing_found": self.nothing_found,
            "not_showing": self.not_showing,
            "waiting": self.waiting,
            "cant_do": self.cant_do,
            "older": self.older,
            "not_covered": self.not_covered,
            "not_covered_folders": list(self.not_covered_folders),
            "not_covered_more_folders": self.not_covered_more_folders,
            "reason": self.reason,
            "todo": self.todo,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Cell | None:
        """Rebuild from ``to_dict`` output (``todo`` is recomputed); None for a state this version doesn't have."""
        state = known_value(CellState, data["state"])
        if state is None:
            return None
        return cls(
            state=state,
            total=data.get("total", 0),
            done=data.get("done", 0),
            nothing_found=data.get("nothing_found", 0),
            not_showing=data.get("not_showing", 0),
            waiting=data.get("waiting", 0),
            cant_do=data.get("cant_do", 0),
            older=data.get("older", 0),
            not_covered=data.get("not_covered", 0),
            not_covered_folders=tuple(data.get("not_covered_folders", ())),
            not_covered_more_folders=data.get("not_covered_more_folders", False),
            reason=data.get("reason", ""),
        )


@dataclass(frozen=True)
class TodoFile:
    """A file that still needs a feature (or, for Plex previews, a re-read)."""

    feature: Feature
    path: str  # canonical local path
    title: str
    item_id: str = ""  # server item id (Plex metadata item id for re-read)
    not_showing: bool = False  # Plex previews: BIF exists but Plex flag missing
    library_id: str = ""  # which library the file is in; the store keys its rows by it


@dataclass
class LibraryResult:
    """Counts for one library."""

    library_id: str
    name: str
    kind: str | None
    total: int
    cells: dict[Feature, Cell]

    def to_dict(self) -> dict[str, Any]:
        """JSON-ready form; cell keys are feature value strings."""
        return {
            "library_id": self.library_id,
            "name": self.name,
            "kind": self.kind,
            "total": self.total,
            "cells": {feature.value: cell.to_dict() for feature, cell in self.cells.items()},
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> LibraryResult:
        """Rebuild from ``to_dict`` output, leaving out cells whose feature or state this version doesn't have."""
        cells: dict[Feature, Cell] = {}
        for key, value in data.get("cells", {}).items():
            feature = known_value(Feature, key)
            cell = Cell.from_dict(value) if feature is not None else None
            if feature is not None and cell is not None:
                cells[feature] = cell
        return cls(
            library_id=data["library_id"],
            name=data["name"],
            kind=data.get("kind"),
            total=data.get("total", 0),
            cells=cells,
        )


@dataclass
class ServerResult:
    """Everything one check found for one server."""

    server_id: str
    name: str
    type: str  # "plex" | "emby" | "jellyfin"
    libraries: list[LibraryResult]
    todo: list[TodoFile]  # todo AND not_showing entries; not serialised by to_dict
    access: str = ""  # e.g. "Reads Plex's database directly" / "No access to Plex's database"
    error: str = ""  # whole-server failure message
    checked_at: float = 0.0
    duration_s: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        """JSON-ready form without the ``todo`` list (the store keeps that in its own table)."""
        return {
            "server_id": self.server_id,
            "name": self.name,
            "type": self.type,
            "libraries": [lib.to_dict() for lib in self.libraries],
            "access": self.access,
            "error": self.error,
            "checked_at": self.checked_at,
            "duration_s": self.duration_s,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ServerResult:
        """Rebuild from ``to_dict`` output; ``todo`` comes back empty."""
        return cls(
            server_id=data["server_id"],
            name=data["name"],
            type=data["type"],
            libraries=[LibraryResult.from_dict(lib) for lib in data.get("libraries", [])],
            todo=[],
            access=data.get("access", ""),
            error=data.get("error", ""),
            checked_at=data.get("checked_at", 0.0),
            duration_s=data.get("duration_s", 0.0),
        )


@dataclass
class CheckProgress:
    """Live state of a running check or re-read."""

    kind: str  # "check" | "reread"
    started_at: float
    reason: str  # "manual" | "nightly" | "after_reread"
    server_name: str = ""
    step: str = ""  # plain words, e.g. "Checking markers"
    done: int = 0
    total: int = 0
    cancelled: bool = False

    def to_dict(self) -> dict[str, Any]:
        """JSON-ready form."""
        return {
            "kind": self.kind,
            "started_at": self.started_at,
            "reason": self.reason,
            "server_name": self.server_name,
            "step": self.step,
            "done": self.done,
            "total": self.total,
            "cancelled": self.cancelled,
        }
