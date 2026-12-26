"""How tests/conftest.py collects: command-line paths grouped by folder, and time for tests that build the docs."""

from pathlib import Path

import pytest

from tests.conftest import _grouped_by_folder, pytest_collection_modifyitems
from tests.docs_toolchain import DOCS_BUILD_TIMEOUT_S

pytestmark = pytest.mark.tooling


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (
            ["tests/markers/test_a.py", "tests/web/test_jobs.py", "tests/markers/test_b.py"],
            ["tests/markers/test_a.py", "tests/markers/test_b.py", "tests/web/test_jobs.py"],
        ),
        (
            ["tests/web/test_jobs.py", "tests/markers/test_a.py::TestX::test_y[a/b]", "tests/test_utils.py",
             "tests/markers/test_a.py::TestX::test_z"],
            ["tests/web/test_jobs.py", "tests/markers/test_a.py::TestX::test_y[a/b]", "tests/markers/test_a.py::TestX::test_z",
             "tests/test_utils.py"],
        ),
        (
            ["tests/markers/credits/test_c.py", "tests/markers/test_a.py", "tests/web/test_jobs.py",
             "tests/markers/credits/test_d.py"],
            ["tests/markers/credits/test_c.py", "tests/markers/credits/test_d.py", "tests/markers/test_a.py",
             "tests/web/test_jobs.py"],
        ),
        (["tests/test_b.py", "tests/test_a.py"], ["tests/test_b.py", "tests/test_a.py"]),
        (["tests"], ["tests"]),
        ([], []),
    ],
    ids=["folder-given-twice", "node-ids", "nested-folders", "one-folder-keeps-its-order", "one-arg", "none"],
)  # fmt: skip
def test_paths_of_one_folder_run_together_in_first_seen_order(args, expected):
    # pytest 9 gives a folder named twice (with another folder's path between) a second collector, and its conftest's
    # fixtures only reach the first: tests/markers after tests/web/test_jobs.py lost `client` and every autouse fixture.
    assert _grouped_by_folder(args, Path("/repo")) == expected


class _Item:
    def __init__(self, fixturenames: list[str], timeout: int | None = None) -> None:
        self.fixturenames = fixturenames
        self.marks = [pytest.mark.timeout(timeout).mark] if timeout else []

    def get_closest_marker(self, name: str):
        return next((mark for mark in self.marks if mark.name == name), None)

    def add_marker(self, decorator) -> None:
        self.marks.append(decorator.mark)


def test_a_test_using_the_built_site_gets_the_build_timeout():
    users = [_Item(["pages", "site"]), _Item(["tmp_path"]), _Item(["site"], timeout=1200)]

    pytest_collection_modifyitems(users)

    assert [[mark.args[0] for mark in item.marks] for item in users] == [[DOCS_BUILD_TIMEOUT_S], [], [1200]]
