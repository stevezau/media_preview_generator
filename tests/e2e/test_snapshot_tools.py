"""The screenshot scripts in ``snapshots/``, with the app and the browser replaced."""

from __future__ import annotations

import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from playwright.sync_api import Error as PlaywrightError

from .snapshots import collect, regen_readme

pytestmark = pytest.mark.tooling


@pytest.mark.parametrize(("broken", "exit_code"), [(None, 0), ("/logs", 1)])
def test_collect_reports_a_skipped_page_and_removes_its_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, broken: str | None, exit_code: int
) -> None:
    config_dirs: list[Path] = []

    @contextmanager
    def fake_app(config_dir: Path, _token: str) -> Iterator[str]:
        assert config_dir.is_dir()
        config_dirs.append(config_dir)
        yield "http://app"

    def goto(url: str, **_kwargs: object) -> None:
        if url == f"http://app{broken}":
            raise PlaywrightError("page timed out")

    playwright = MagicMock()
    page = playwright.return_value.__enter__.return_value.chromium.launch.return_value.new_context.return_value.new_page
    page.return_value.goto.side_effect = goto
    monkeypatch.setattr(collect, "running_app", fake_app)
    monkeypatch.setattr(collect, "complete_setup", lambda *_: None)
    monkeypatch.setattr(collect, "login_cookie", lambda *_: {})
    monkeypatch.setattr(collect, "sync_playwright", playwright)

    assert collect.collect(tmp_path / "out") == exit_code

    pages = [path for path, _name in collect.SURFACES if path != broken]
    captures = len(collect.THEMES) * len(collect.VIEWPORTS)
    assert page.return_value.screenshot.call_count == len(pages) * captures
    assert [path.exists() or path.parent.exists() for path in config_dirs] == [False]


def test_readme_screenshots_show_the_newest_release_wherever_it_was_tagged(monkeypatch: pytest.MonkeyPatch) -> None:
    tags = "5.5.0\n5.10.0\n5.6.1\n6.0.0rc1\nplugin-v10.11.1.3\nemby-plugin-1.0.0\nmarker-agent-v1.3.1\n"
    commands: list[list[str]] = []

    def git(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, stdout=tags, stderr="")

    monkeypatch.setattr(regen_readme.subprocess, "run", git)

    assert regen_readme._latest_release_tag() == "5.10.0"
    # ``git describe`` only sees tags reachable from HEAD, and release tags sit on main's merge commits.
    assert commands == [["git", "tag", "--list"]]


def test_readme_worker_rows_are_named_as_the_pool_names_them() -> None:
    names = [row["worker_name"] for row in regen_readme._fake_worker_statuses() if not row.get("node")]

    gpu = [name for name in names if name.startswith("GPU")]
    cpu = [name for name in names if name.startswith("CPU")]
    assert [name.split(" (")[0] for name in gpu] == [f"GPU Worker {n}" for n in range(1, len(gpu) + 1)]
    assert cpu == [f"CPU Worker {n}" for n in range(1, len(cpu) + 1)]
    assert gpu and cpu and len(gpu) + len(cpu) == len(names)
