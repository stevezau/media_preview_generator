"""The loudness guard's shared proofs under parallel checks, and what its read-back blames on Plex."""

# ruff: noqa: F811 - imported fixtures
from __future__ import annotations

import time

import pytest

from media_preview_generator.loudness import guard
from media_preview_generator.markers.publishers.base import Capability, PublishError
from tests.loudness.guard_fixtures import _remote_loudness_db, served  # noqa: F401 - fixtures

from .guard_fixtures import guarded_fixture  # noqa: F401


def _cleared_by_another_thread(monkeypatch, db, stamp: str) -> None:
    """A write on another thread clears ``stamp`` while this one reads the clock to judge its age."""
    clock = time.monotonic

    def monotonic() -> float:
        setattr(db, stamp, None)
        return clock()

    setattr(db, stamp, clock())
    monkeypatch.setattr(guard.time, "monotonic", monotonic)


def test_an_identity_proof_another_thread_clears_is_still_judged_as_it_was_read(guarded, monkeypatch):
    db, _, server = guarded
    _cleared_by_another_thread(monkeypatch, db, "_identity_proven_at")
    db._identity(trust_recent=True)
    server.query.assert_not_called()


def test_a_schema_proof_another_thread_clears_is_still_judged_as_it_was_read(guarded, monkeypatch):
    db, _, _ = guarded
    _cleared_by_another_thread(monkeypatch, db, "_schema_proven_at")
    monkeypatch.setattr(guard, "check_schema", lambda conn: pytest.fail("proved again"))
    db.check_schema_for_read(None)


def test_a_nodes_identity_another_thread_clears_is_still_judged_as_it_was_read(monkeypatch):
    db = _remote_loudness_db()
    db._read = ("plex-a", "1.43.4.10903-e5521bd8c")
    _cleared_by_another_thread(monkeypatch, db, "_identity_read_at")
    assert db._identity(trust_recent=True) == ("plex-a", "1.43.4.10903-e5521bd8c")
    db.server.query.assert_not_called()


def test_an_empty_answer_from_plex_is_checked_again_and_named(served):
    db, server, expected, _, _ = served
    server.query.side_effect = lambda path: None
    db._identity_proven_at = time.monotonic()
    with pytest.raises(PublishError) as caught:
        db.verify_streams([expected])
    assert caught.value.state is Capability.UNREACHABLE
    assert str(caught.value) == (
        "Couldn't confirm the loudness in Plex: Plex sent an empty answer. It is checked again on the next job."
    )


def test_a_fault_in_the_comparison_is_not_blamed_on_plex(served, monkeypatch):
    db, _, expected, _, _ = served

    def broken(extra_data):
        raise TypeError("a bug in this app")

    monkeypatch.setattr(guard, "decode_extra_data", broken)
    with pytest.raises(TypeError, match="a bug in this app"):
        db.verify_streams([expected])


def test_a_fault_while_reading_the_identity_is_not_blamed_on_plex(guarded):
    db, _, server = guarded
    server.query.side_effect = AttributeError("a bug in this app")
    with pytest.raises(AttributeError, match="a bug in this app"):
        db._identity()
