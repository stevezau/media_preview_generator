"""Workflows start when the files they test change, and not for changes they can't catch anything in."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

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


class TestNodeWorkflows:
    @pytest.mark.parametrize("name", ["macos-node.yml", "windows-node.yml"])
    def test_a_change_to_any_test_file_it_runs_starts_it(self, name: str) -> None:
        # Before, tests/markers/test_plex_remote.py ran on macOS and Windows but a pull request changing only that
        # file started neither, so a timing bug in it showed up only on the next node change.
        workflow = _load(name)
        files = _test_files_run(workflow)
        assert files, f"{name} runs no test files this test can find"
        filters = _triggers(workflow)["pull_request"]["paths"]
        assert [f for f in files if not _watched(f, filters)] == []
        for f in files:
            assert (REPO_ROOT / f).is_file(), f"{name} lists {f}, which doesn't exist"

    @pytest.mark.parametrize("name", ["macos-node.yml", "windows-node.yml"])
    def test_a_change_to_the_chapter_module_they_test_starts_them(self, name: str) -> None:
        filters = _triggers(_load(name))["pull_request"]["paths"]
        assert _watched("media_preview_generator/processing/chapters.py", filters)


class TestCodeQL:
    def test_pull_requests_that_change_only_docs_or_tests_skip_it(self) -> None:
        ignored = _triggers(_load("codeql.yml"))["pull_request"]["paths-ignore"]
        for path in (
            "docs/guides.md",
            "README.md",
            "LICENSE",
            "unraid-templates/app.xml",
            "tests/test_config.py",
            "tests/e2e/conftest.py",
        ):
            assert _watched(path, ignored), path
        for path in (
            "media_preview_generator/utils.py",
            "media_preview_generator/web/static/js/app.js",
            ".github/workflows/ci.yml",
        ):
            assert not _watched(path, ignored), path

    def test_every_push_to_dev_and_the_weekly_run_scan_everything(self) -> None:
        triggers = _triggers(_load("codeql.yml"))
        assert triggers["push"] == {"branches": ["dev"]}
        assert triggers["schedule"]


class TestDocsWorkflows:
    def test_docs_check_watches_only_pushes_ci_skips(self) -> None:
        # ci.yml runs the docs tests (typecheck + tooling) on every other push to dev; docs-check covering those too
        # ran the same Jekyll build twice.
        ci_skips = _triggers(_load("ci.yml"))["push"]["paths-ignore"]
        own = ".github/workflows/docs-check.yml"
        paths = _triggers(_load("docs-check.yml"))["push"]["paths"]
        assert {"docs/**", "*.md"} <= set(paths)
        assert [p for p in paths if p != own and p not in ci_skips] == []

    @pytest.mark.parametrize("folder", ["design", "benchmark", "superpowers"])
    def test_the_site_deploy_skips_folders_the_site_leaves_out(self, folder: str) -> None:
        config = yaml.safe_load((REPO_ROOT / "docs" / "_config.yml").read_text(encoding="utf-8"))
        assert f"{folder}/" in config["exclude"]
        paths = _triggers(_load("docs.yml"))["push"]["paths"]
        assert not _watched(f"docs/{folder}/note.md", paths)
        assert _watched("docs/guides.md", paths)
