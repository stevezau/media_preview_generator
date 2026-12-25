"""``--record-mode`` lets the cassette tests, and only them, reach a live server (tests/conftest.py)."""

from __future__ import annotations

import pytest

from tests.helpers.probe_run import run_probe

pytestmark = pytest.mark.tooling

# 192.0.2.0/24 is reserved for documentation. Resolving a numeric address asks no DNS server.
PROBE = """
import socket

import pytest


def reached():
    try:
        socket.getaddrinfo("192.0.2.7", 32400)
    except socket.gaierror:
        return False
    return True


@pytest.mark.vcr
def test_a_cassette_test():
    assert reached() is CASSETTE_TEST_REACHES


def test_any_other_test():
    assert reached() is False
"""


@pytest.mark.parametrize(
    ("options", "cassette_test_reaches"),
    [(["--record-mode=once"], True), (["--record-mode=none"], False), ([], False)],
    ids=["recording", "replay-asked-for", "replay-by-default"],
)
def test_only_a_recording_cassette_test_reaches_a_server(tmp_path, options, cassette_test_reaches):
    source = f"CASSETTE_TEST_REACHES = {cassette_test_reaches!r}\n{PROBE}"
    assert "2 passed" in run_probe(tmp_path, source, *options)
