"""Folder mapping rows as they are stored: an app folder is kept without trailing separators, so everything that
matches a path against a row (a job, the node, Test access, the Nodes page) picks the same row."""

from __future__ import annotations

import pytest

from media_preview_generator.nodes import mappings as nm
from media_preview_generator.nodes import settings as ns
from media_preview_generator.nodes.protocol import PathMapping, map_app_path


def _stored(*rows: tuple[str, str]) -> list[dict[str, str]]:
    stored, err = ns.normalise_mappings([{"app_prefix": app, "node_prefix": node} for app, node in rows])
    assert err == "" and stored is not None
    return stored


@pytest.mark.parametrize(
    ("typed", "stored"),
    [
        ("/media", "/media"),
        ("/media/", "/media"),
        ("/media//", "/media"),
        ("/media\\", "/media"),
        ("/", "/"),
        ("//", "/"),
    ],
)
def test_an_app_folder_is_stored_without_trailing_separators(typed, stored):
    assert _stored((typed, "/mnt")) == [{"app_prefix": stored, "node_prefix": "/mnt"}]


@pytest.mark.parametrize("twin", ["/media/", "/media//", "/media\\"])
def test_one_app_folder_typed_two_ways_is_refused(twin):
    rows, err = ns.normalise_mappings(
        [{"app_prefix": "/media", "node_prefix": "/a"}, {"app_prefix": twin, "node_prefix": "/b"}]
    )
    assert rows is None and "twice" in err


@pytest.mark.parametrize(
    ("rows", "path", "node_path"),
    [
        ([("/media\\", "/mnt")], "/media/Movies/a.mkv", "/mnt/Movies/a.mkv"),
        ([("//", "/mnt")], "/media/a.mkv", "/mnt/media/a.mkv"),
        ([("/m//", "/A"), ("/m/x", "/B")], "/m/x/f.mkv", "/B/f.mkv"),
        ([("/m/", "/A"), ("/m/x", "/B")], "/m/y/f.mkv", "/A/y/f.mkv"),
    ],
    ids=["backslash", "root-typed-twice", "longer-row-inside", "outside-the-inner-row"],
)
def test_a_job_and_test_access_use_the_same_stored_row(rows, path, node_path):
    stored = [PathMapping.from_json(row) for row in _stored(*rows)]

    assert map_app_path(path, stored) == node_path
    judged = nm._covering_row(path, stored)
    assert judged is not None and map_app_path(path, [judged]) == node_path
