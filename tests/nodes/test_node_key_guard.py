"""The one check of the key a caller sends, for every guarded route a node serves."""

from __future__ import annotations

import pytest

from media_preview_generator.nodes.server import identity

KEY = b"the-node-key"
CALLER = "192.0.2.7"


@pytest.fixture
def limit():
    """A single wrong key holds its caller back, and time stands still."""
    return identity.WrongKeyLimit(burst=1, clock=lambda: 0.0)


@pytest.mark.parametrize("header", ["Bearer the-node-key", "Bearer  the-node-key "], ids=["exact", "extra-spaces"])
def test_the_nodes_key_is_taken_and_costs_the_caller_nothing(limit, header):
    assert identity.check_caller(header, KEY, limit, CALLER) == (True, 0)
    assert limit.blocked_for(CALLER) == 0


@pytest.mark.parametrize(
    "header",
    ["", "the-node-key", "Basic the-node-key", "Bearer", "Bearer ", "Bearer the-node-kez", "Bearer the-node-key\u00e9",
     "Bearer \udcff"],
    ids=["none", "no-scheme", "basic", "scheme-only", "blank", "wrong", "non-ascii", "undecodable"],
)  # fmt: skip
def test_anything_else_is_refused_and_counted_against_the_caller(limit, header):
    assert identity.check_caller(header, KEY, limit, CALLER) == (False, 0)
    assert limit.blocked_for(CALLER) > 0


@pytest.mark.parametrize(
    ("key", "sent", "gets_in"),
    [("k" * 32, "k" * 32, True), ("k" * 32, "wrong", False), ("k" * 31, "k" * 31, False)],
    ids=["right", "wrong", "right-but-short"],
)
def test_a_held_back_caller_gets_in_only_with_a_right_key_nobody_could_guess(limit, key, sent, gets_in):
    """With a short key, letting the right one in would tell a guesser over the limit which guess it was."""
    limit.note_wrong(CALLER)

    accepted, wait_s = identity.check_caller(f"Bearer {sent}", key.encode(), limit, CALLER)

    assert (accepted, wait_s > 0) == (gets_in, not gets_in)
