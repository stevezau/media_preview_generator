"""The committed cassettes are public: no credential, server address or anything else the scrubber replaces is in one.

Run this after every recording, before committing it (tests/servers/cassettes/README.md).
"""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlparse

import pytest
import yaml

from tests.helpers.vcr_scrub import _scrub_request_uri, _scrub_response_body

pytestmark = pytest.mark.tooling

CASSETTES = sorted((Path(__file__).parent / "servers" / "cassettes").rglob("*.yaml"))
CREDENTIAL_NAME = re.compile(r"token|auth|cookie|api_?key|secret|password", re.IGNORECASE)
# ``X-Plex-Token=abc``, ``"AccessToken": "abc"`` or ``authToken="abc"`` inside a body.
CREDENTIAL_IN_BODY = re.compile(r"""(?:token|api_?key)"?\s*[=:]\s*"?([^"&\s,}>]+)""", re.IGNORECASE)

every_cassette = pytest.mark.parametrize("path", CASSETTES, ids=lambda path: f"{path.parent.name}/{path.stem}")


def _interactions(path: Path) -> list[dict]:
    return yaml.safe_load(path.read_text(encoding="utf-8"))["interactions"]


def _leaks(interaction: dict) -> list[str]:
    """Name every credential and server address in a request and its answer that isn't a ``FAKE_`` value.

    A leaked credential's value stays out: the list reaches CI logs.
    """
    request, response = interaction["request"], interaction["response"]
    url = urlparse(request["uri"])
    named = parse_qsl(url.query)
    for headers in (request["headers"], response["headers"]):
        named += [(name, value) for name, values in headers.items() for value in values]

    leaks = [] if url.netloc == "fake-server" else [f"host: {url.netloc}"]
    leaks += [name for name, value in named if CREDENTIAL_NAME.search(name) and "FAKE_" not in value]
    for body in (request["body"], response["body"]["string"]):
        text = body.decode("utf-8", errors="replace") if isinstance(body, bytes) else str(body or "")
        leaks += ["body" for value in CREDENTIAL_IN_BODY.findall(text) if "FAKE_" not in value]
    return leaks


def test_the_cassettes_are_found():
    assert CASSETTES


def test_every_name_scrubbed_while_recording_is_checked(vcr_config):
    scrubbed = [name for key in ("filter_headers", "filter_query_parameters") for name, _ in vcr_config[key]]

    assert [name for name in scrubbed if not CREDENTIAL_NAME.search(name)] == []


@every_cassette
def test_a_cassette_holds_no_credential_and_no_server_address(path):
    assert [leak for interaction in _interactions(path) for leak in _leaks(interaction)] == []


@every_cassette
def test_the_scrubber_would_change_nothing_in_a_cassette(path):
    for interaction in _interactions(path):
        recorded = interaction["response"]
        _scrub_request_uri(SimpleNamespace(uri=interaction["request"]["uri"]))
        scrubbed = _scrub_response_body(copy.deepcopy(recorded))
        assert scrubbed["headers"] == recorded["headers"]
        try:
            # The scrubber may write JSON with other spacing than the server did.
            assert json.loads(scrubbed["body"]["string"]) == json.loads(recorded["body"]["string"])
        except json.JSONDecodeError:
            assert scrubbed["body"]["string"] == recorded["body"]["string"]


@pytest.mark.parametrize(
    ("request_part", "response_part", "leak"),
    [
        ({"uri": "http://192.0.2.7:8096/Items"}, {}, "host: 192.0.2.7:8096"),
        ({"uri": "http://fake-server/Items?api_key=real"}, {}, "api_key"),
        ({"uri": "http://fake-server/?X-Plex-Token=real"}, {}, "X-Plex-Token"),
        ({"headers": {"X-Emby-Token": ["real"]}}, {}, "X-Emby-Token"),
        ({"headers": {"authorization": ["MediaBrowser real"]}}, {}, "authorization"),
        ({"body": '{"AccessToken": "real"}'}, {}, "body"),
        ({}, {"headers": {"Set-Cookie": ["session=real"]}}, "Set-Cookie"),
        ({}, {"body": {"string": '<Video thumb="/t/1?X-Plex-Token=real" />'}}, "body"),
    ],
    ids=[
        "host",
        "api-key-query",
        "plex-token-query",
        "emby-header",
        "authorization-header",
        "request-body",
        "set-cookie",
        "response-body",
    ],
)
def test_the_check_names_what_leaked(request_part, response_part, leak):
    interaction = {
        "request": {"uri": "http://fake-server/", "headers": {}, "body": None} | request_part,
        "response": {"headers": {}, "body": {"string": ""}} | response_part,
    }
    assert _leaks(interaction) == [leak]
