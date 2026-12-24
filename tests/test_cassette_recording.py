"""``--record-mode`` lets the cassette tests, and only them, reach a live server (tests/conftest.py)."""

from __future__ import annotations

import pytest

from tests.helpers.probe_run import run_probe

pytestmark = pytest.mark.tooling

# 192.0.2.0/24 is reserved for documentation. Resolving a numeric address asks no DNS server.
PROBE = """
import os
import socket

import pytest


def reached():
    try:
        socket.getaddrinfo("192.0.2.7", 32400)
    except socket.gaierror:
        return False, os.environ.get("PLEX_URL"), os.environ.get("PLEX_TOKEN")
    return True, os.environ.get("PLEX_URL"), os.environ.get("PLEX_TOKEN")


@pytest.mark.vcr
def test_a_cassette_test():
    assert reached() == CASSETTE_TEST_SEES


def test_any_other_test():
    assert reached() == (False, None, None)
"""


@pytest.mark.parametrize(
    ("options", "cassette_test_sees"),
    [
        (["--record-mode=once"], (True, "http://192.0.2.7:32400", "shell-token")),
        (["--record-mode=none"], (False, None, None)),
        ([], (False, None, None)),
    ],
    ids=["recording", "replay-asked-for", "replay-by-default"],
)
def test_only_a_recording_cassette_test_reaches_the_shells_plex(tmp_path, options, cassette_test_sees):
    source = f"CASSETTE_TEST_SEES = {cassette_test_sees!r}\n{PROBE}"
    shell = {"PLEX_URL": "http://192.0.2.7:32400", "PLEX_TOKEN": "shell-token"}
    assert "2 passed" in run_probe(tmp_path, source, *options, env=shell)
