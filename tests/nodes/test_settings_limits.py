"""The limits on a node's name, address and number of folder mappings, at the limit and one over."""

from __future__ import annotations

from media_preview_generator.nodes import settings as ns

_KEY = "k" * 32
_URL_BASE = "http://nuc.lan:9494/"


def _validate(**fields):
    node = {"name": "nuc", "url": "http://nuc.lan:9494", "key": _KEY, **fields}
    return ns.validate_node(node, existing=None, others=[])


def _rows(count: int) -> list[dict[str, str]]:
    return [{"app_prefix": f"/media/{i}", "node_prefix": f"/mnt/{i}"} for i in range(count)]


def test_a_name_at_the_limit_is_kept():
    record, err = _validate(name="n" * ns.NAME_MAX_LEN)

    assert err == ""
    assert record["name"] == "n" * ns.NAME_MAX_LEN


def test_a_name_one_over_the_limit_is_refused():
    record, err = _validate(name="n" * (ns.NAME_MAX_LEN + 1))

    assert record is None
    assert err == f"The node's name must be at most {ns.NAME_MAX_LEN} characters"


def test_an_address_at_the_limit_is_kept():
    url = _URL_BASE + "a" * (ns.URL_MAX_LEN - len(_URL_BASE))

    record, err = _validate(url=url)

    assert err == ""
    assert record["url"] == url


def test_an_address_one_over_the_limit_is_refused():
    record, err = _validate(url=_URL_BASE + "a" * (ns.URL_MAX_LEN + 1 - len(_URL_BASE)))

    assert record is None
    assert err


def test_the_most_folder_mappings_are_kept():
    record, err = _validate(path_mappings=_rows(ns.MAX_MAPPINGS))

    assert err == ""
    assert len(record["path_mappings"]) == ns.MAX_MAPPINGS


def test_one_folder_mapping_too_many_is_refused():
    record, err = _validate(path_mappings=_rows(ns.MAX_MAPPINGS + 1))

    assert record is None
    assert err == f"Use at most {ns.MAX_MAPPINGS} folder mappings"
