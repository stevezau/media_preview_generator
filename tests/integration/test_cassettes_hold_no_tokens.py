"""No committed VCR cassette holds a real credential.

``record-cassettes.sh`` runs this after a recording, and CI runs it with the tooling tests. It reads the cassettes
themselves, so it still catches a token when the scrubbing in ``tests/conftest.py`` (``vcr_config``) missed one.
"""

from __future__ import annotations

from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import pytest
import yaml

pytestmark = pytest.mark.tooling

CASSETTES = Path(__file__).resolve().parents[1] / "cassettes"

# Lower case, as neither header names nor these parameters are case-sensitive to the servers.
SECRET_HEADERS = frozenset(
    {
        "x-plex-token",
        "x-emby-token",
        "authorization",
        "cookie",
        "set-cookie",
        "private-network-access-id",
        "private-network-access-name",
    }
)
SECRET_QUERY_PARAMETERS = frozenset({"x-plex-token", "api_key"})


def _leaks(cassette: dict) -> list[str]:
    """Name every secret whose value isn't a ``FAKE_`` placeholder. The values stay out: this text reaches CI logs."""
    leaks = []
    for interaction in cassette["interactions"]:
        request = interaction["request"]
        # Both sides: vcrpy's own header filter covers requests only.
        for side, message in (("request", request), ("response", interaction["response"])):
            for name, values in (message.get("headers") or {}).items():
                values = values if isinstance(values, list) else [values]
                if name.lower() in SECRET_HEADERS and not all(str(value).startswith("FAKE_") for value in values):
                    leaks.append(f"{side} header {name}")
        for name, value in parse_qsl(urlsplit(request["uri"]).query, keep_blank_values=True):
            if name.lower() in SECRET_QUERY_PARAMETERS and not value.startswith("FAKE_"):
                leaks.append(f"query parameter {name}")
    return leaks


def _cassette(*, request: dict | None = None, response: dict | None = None, uri: str = "http://fake-server/") -> dict:
    return {
        "interactions": [{"request": {"uri": uri, "headers": request or {}}, "response": {"headers": response or {}}}]
    }


def test_committed_cassettes_hold_placeholders_only():
    cassettes = sorted(CASSETTES.glob("*/*.yaml"))
    assert cassettes, f"no cassettes under {CASSETTES}"

    leaks = {
        str(path.relative_to(CASSETTES)): found
        for path in cassettes
        if (found := _leaks(yaml.safe_load(path.read_text(encoding="utf-8"))))
    }

    assert leaks == {}


@pytest.mark.parametrize(
    ("cassette", "leak"),
    [
        (_cassette(request={"X-Plex-Token": ["secret"]}), "request header X-Plex-Token"),
        (_cassette(request={"authorization": ["FAKE_AUTH", "secret"]}), "request header authorization"),
        (_cassette(response={"Set-Cookie": ["session=secret"]}), "response header Set-Cookie"),
        (_cassette(response={"Set-Cookie": "session=secret"}), "response header Set-Cookie"),
        (_cassette(uri="http://fake-server/library?type=1&X-Plex-Token=secret"), "query parameter X-Plex-Token"),
        (_cassette(uri="http://fake-server/Items?api_key=secret"), "query parameter api_key"),
    ],
)
def test_a_real_value_is_named_without_showing_it(cassette, leak):
    assert _leaks(cassette) == [leak]


def test_placeholders_and_other_headers_are_no_leak():
    cassette = _cassette(
        request={"X-Emby-Token": ["FAKE_EMBY_TOKEN"], "Accept": ["application/json"]},
        response={"Access-Control-Allow-Headers": ["X-Emby-Token"]},
        uri="http://fake-server/library?type=1&X-Plex-Token=FAKE_PLEX_TOKEN",
    )

    assert _leaks(cassette) == []


def test_every_name_scrubbed_while_recording_is_checked(vcr_config):
    assert {name.lower() for name, _ in vcr_config["filter_headers"]} <= SECRET_HEADERS
    assert {name.lower() for name, _ in vcr_config["filter_query_parameters"]} <= SECRET_QUERY_PARAMETERS
