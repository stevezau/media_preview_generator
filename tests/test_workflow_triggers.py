"""Workflows start when the files they test change, and not for changes they can't catch anything in."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest
import yaml

from scripts.node_release_check import node_module_files

pytestmark = pytest.mark.tooling

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = REPO_ROOT / ".github" / "workflows"


def _load(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def _triggers(workflow: dict) -> dict:
    # PyYAML reads the bare key `on` as True.
    return workflow.get(True) or workflow["on"]


def _glob_regex(pattern: str) -> re.Pattern[str]:
    """GitHub's path-filter glob: ``**`` crosses folders, ``*`` stays inside one."""
    parts = re.split(r"(\*\*/?|\*)", pattern)
    body = "".join(".*" if part in ("**", "**/") else "[^/]*" if part == "*" else re.escape(part) for part in parts)
    return re.compile(body + r"\Z")


def _watched(path: str, filters: list[str]) -> bool:
    """Whether a change to ``path`` starts a workflow with these ``paths`` (the last matching pattern wins)."""
    watched = False
    for pattern in filters:
        negated = pattern.startswith("!")
        if _glob_regex(pattern.lstrip("!")).match(path):
            watched = not negated
    return watched


def _imported_test_modules(files: list[str]) -> set[str]:
    """``files`` and every module under tests/ they import, directly or through one another."""
    seen: set[str] = set()
    todo = list(files)
    while todo:
        path = todo.pop()
        if path in seen or not (REPO_ROOT / path).is_file():
            continue
        seen.add(path)
        for node in ast.walk(ast.parse((REPO_ROOT / path).read_text(encoding="utf-8"))):
            modules: list[str] = []
            if isinstance(node, ast.ImportFrom):
                package = path.split("/")[: -node.level] if node.level else []
                base = ".".join([*package, *([node.module] if node.module else [])])
                modules = [base, *(f"{base}.{alias.name}" for alias in node.names)]
            elif isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            todo += [f"{m.replace('.', '/')}.py" for m in modules if m.startswith("tests.")]
    return seen


def _test_files_run(workflow: dict) -> list[str]:
    files: list[str] = []
    for job in workflow["jobs"].values():
        for step in job.get("steps", []):
            if "pytest" in step.get("run", ""):
                files += re.findall(r"tests/[\w/]+\.py", step["run"])
    return files


class TestGlobMatching:
    @pytest.mark.parametrize(
        ("path", "filters", "expected"),
        [
            ("nodes/a/b.py", ["nodes/**"], True),
            (
                "media_preview_generator/markers/publishers/plex_db.py",
                ["media_preview_generator/markers/publishers/plex_*.py"],
                True,
            ),
            (
                "media_preview_generator/markers/publishers/emby.py",
                ["media_preview_generator/markers/publishers/plex_*.py"],
                False,
            ),
            ("nodes/macos/README-worker.md", ["nodes/**", "!nodes/macos/README-worker.md"], False),
            ("tests/x/y.py", ["tests/*.py"], False),
        ],
    )
    def test_matches_like_github(self, path: str, filters: list[str], expected: bool) -> None:
        assert _watched(path, filters) is expected


class TestAfterAMerge:
    @pytest.mark.parametrize("name", ["macos-node.yml", "windows-node.yml", "macos-worker-node.yml", "plugins-ci.yml"])
    def test_a_merge_into_dev_starts_it_for_the_same_files(self, name: str) -> None:
        # A pull request may merge without the latest dev in it, so two that clash first meet on dev.
        triggers = _triggers(_load(name))
        assert triggers["push"] == {"branches": ["dev"], "paths": triggers["pull_request"]["paths"]}


class TestMacsAreScarce:
    @pytest.mark.parametrize("name", ["macos-node.yml", "macos-worker-node.yml"])
    def test_a_run_needs_one_mac(self, name: str) -> None:
        # GitHub often has none free for 15 minutes and cancels the job, so each extra one is another way to turn red.
        jobs = _load(name)["jobs"].values()
        assert [job["runs-on"] for job in jobs] == ["macos-15"]

    def test_a_run_no_mac_took_is_started_again(self) -> None:
        # The restarter goes by file name, so a renamed or new Mac workflow would silently get no restarts.
        script = _load("mac-restart.yml")["jobs"]["restart"]["steps"][0]["run"]
        on_a_mac = [
            path.name
            for path in WORKFLOWS.glob("*.yml")
            if "pull_request" in _triggers(_load(path.name)) and "runs-on: macos" in path.read_text(encoding="utf-8")
        ]
        assert sorted(re.findall(r"[\w-]+\.yml", script)) == sorted(on_a_mac)


class TestNodeWorkflows:
    @pytest.mark.parametrize("name", ["macos-node.yml", "windows-node.yml", "macos-worker-node.yml"])
    def test_a_change_to_any_test_file_it_runs_starts_it(self, name: str) -> None:
        # A test file that runs on macOS and Windows but starts neither shows its own bug only on the next node change.
        workflow = _load(name)
        files = _test_files_run(workflow)
        assert files, f"{name} runs no test files this test can find"
        filters = _triggers(workflow)["pull_request"]["paths"]
        assert [f for f in files if not _watched(f, filters)] == []
        for f in files:
            assert (REPO_ROOT / f).is_file(), f"{name} lists {f}, which doesn't exist"

    @pytest.mark.parametrize("name", ["macos-node.yml", "windows-node.yml"])
    def test_a_change_to_a_helper_its_tests_import_starts_it(self, name: str) -> None:
        workflow = _load(name)
        files = _test_files_run(workflow)
        # The test runner also loads the conftest.py of every folder above a test file, and what those import.
        conftests = [f"{folder.as_posix()}/conftest.py" for f in files for folder in Path(f).parents if folder.name]
        helpers = _imported_test_modules([*files, *conftests])
        assert {"tests/markers/plex_db_fixture.py", "tests/conftest.py", "tests/module_app.py"} <= helpers
        filters = _triggers(workflow)["pull_request"]["paths"]
        assert sorted(f for f in helpers if not _watched(f, filters)) == []

    def test_every_installer_script_test_runs_on_a_mac_and_their_helper_starts_it(self) -> None:
        # run_bash picks macOS's bash 3.2 only on a Mac; anywhere else a bash 4 feature in a script passes.
        workflow = _load("macos-worker-node.yml")
        helpers_users = sorted(
            path.relative_to(REPO_ROOT).as_posix()
            for path in (REPO_ROOT / "tests" / "nodes").glob("test_*.py")
            if "tests.nodes.macos_sh" in path.read_text(encoding="utf-8")
        )

        # test_plex_db_macos.py runs on the node's Mac.
        on_a_mac = set(_test_files_run(workflow)) | set(_test_files_run(_load("macos-node.yml")))
        assert helpers_users and set(helpers_users) <= on_a_mac
        assert _watched("tests/nodes/macos_sh.py", _triggers(workflow)["pull_request"]["paths"])

    @pytest.mark.parametrize("name", ["macos-node.yml", "windows-node.yml"])
    def test_a_change_to_the_chapter_module_they_test_starts_them(self, name: str) -> None:
        filters = _triggers(_load(name))["pull_request"]["paths"]
        assert _watched("media_preview_generator/processing/chapters.py", filters)

    @pytest.mark.parametrize("name", ["macos-node.yml", "windows-node.yml"])
    def test_a_change_to_any_module_the_node_loads_starts_it(self, name: str) -> None:
        filters = _triggers(_load(name))["pull_request"]["paths"]
        assert [f for f in node_module_files() if not _watched(f, filters)] == []


@pytest.mark.docs
class TestDocsWorkflows:
    def test_docs_check_watches_only_pushes_ci_skips(self) -> None:
        # ci.yml runs the docs tests (typecheck + tooling) on every other push to dev; docs-check covering those too
        # ran the same Jekyll build twice.
        ci_skips = _triggers(_load("ci.yml"))["push"]["paths-ignore"]
        own = ".github/workflows/docs-check.yml"
        paths = _triggers(_load("docs-check.yml"))["push"]["paths"]
        assert {"docs/**", "*.md"} <= set(paths)
        assert [p for p in paths if p != own and p not in ci_skips] == []
