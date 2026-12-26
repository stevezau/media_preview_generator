"""The link's shared contract: codes, the app's address, and limits that have to fit each other."""

import re

import pytest

from media_preview_generator.nodes import executor, protocol, registry
from media_preview_generator.nodes.link import wire


def test_a_new_code_reads_well_and_is_accepted_back():
    codes = {wire.new_code() for _ in range(200)}

    assert len(codes) == 200
    for code in codes:
        assert re.fullmatch(r"[2-9A-HJKMNP-TV-Z]{4}-[2-9A-HJKMNP-TV-Z]{4}", code)
        assert wire.clean_code(code) == code.replace("-", "")


@pytest.mark.parametrize("typed", ["k7qf-29xm", " K7QF29XM ", "K7QF 29XM", "k7qf-29xm\n"])
def test_a_code_is_accepted_however_it_was_typed(typed):
    assert wire.clean_code(typed) == "K7QF29XM"


@pytest.mark.parametrize(
    "raw", [None, 12345678, "", "K7QF-29X", "K7QF-29XMM", "K7QF-29X0", "K7QF-29Xé", "K" * 5000, ["K"]]
)
def test_what_cannot_be_a_code_gives_an_empty_string(raw):
    assert wire.clean_code(raw) == ""


@pytest.mark.parametrize(
    ("raw", "url"),
    [
        ("http://192.168.1.10:8080", "http://192.168.1.10:8080"),
        ("  http://nas:8080/ ", "http://nas:8080"),
        ("https://home.example/previews/", "https://home.example/previews"),
        ("http://[fd00::10]:8080", "http://[fd00::10]:8080"),
    ],
)
def test_the_apps_address_keeps_its_path(raw, url):
    assert wire.clean_app_url(raw) == (url, "")


@pytest.mark.parametrize(
    "raw",
    ["", "192.168.1.10:8080", "ftp://nas", "http://", "http://nas:0", "http://nas:99999", "http://na s:8080",
     "http://user:pw@nas:8080", "http://nas:8080/?a=1", "http://nas:8080/#x", "http://nas/" + "a" * 600],
)  # fmt: skip
def test_what_is_not_an_address_is_refused_naming_the_setting(raw):
    url, message = wire.clean_app_url(raw)

    assert url is None
    assert message.startswith("APP_URL must be")


def test_every_refusal_has_a_status():
    kinds = {value for name, value in vars(wire).items() if name.startswith("KIND_") and isinstance(value, str)}

    assert kinds == set(wire.KIND_STATUS)


def test_the_limits_fit_each_other():
    # A piece has to fit the app's and nginx's 1 MiB, the node has to outwait the app's hold, and a node that lost its
    # connection has to be back before it gives its own task up.
    assert wire.PIECE_BYTES < 1024 * 1024
    assert wire.HOLD_S < wire.NEXT_READ_TIMEOUT_S <= wire.GONE_S
    assert wire.NEXT_READ_TIMEOUT_S + max(wire.RETRY_DELAYS_S) < protocol.TASK_UNPOLLED_EXPIRY_S
    # The app waits longer for a node that calls it, and gives a task up before the node does.
    assert executor.NODE_GONE_AFTER_S < registry.LINKED_GONE_AFTER_S < protocol.TASK_UNPOLLED_EXPIRY_S
