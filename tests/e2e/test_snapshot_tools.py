"""The screenshot scripts in ``snapshots/``, with the app and the browser replaced."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from playwright.sync_api import Error as PlaywrightError

from .snapshots import collect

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
