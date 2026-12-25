"""uv.lock is the one list of Python package versions: the image, CI and Dependabot use it, and CI fails on drift.

The macOS worker installer's use of it is tested in tests/nodes/test_macos_lock.py.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.tooling

WORKFLOWS = sorted((ROOT / ".github" / "workflows").glob("*.yml"))
ACTION = ROOT / ".github" / "actions" / "install-app" / "action.yml"


def test_the_image_installs_only_what_the_lock_has():
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")

    assert "COPY pyproject.toml uv.lock ./" in dockerfile
    assert "uv export --locked --no-emit-project" in dockerfile
    assert "--require-hashes -r requirements.txt" in dockerfile
    # The app's own wheel is the only other one built, without resolving anything.
    builds = [line for line in dockerfile.splitlines() if "pip3 wheel" in line]
    assert all("--require-hashes" in line or "--no-deps ." in line for line in builds), builds


def test_the_ci_install_step_installs_the_lock_with_hashes():
    [step] = yaml.safe_load(ACTION.read_text(encoding="utf-8"))["runs"]["steps"]

    assert 'uv export --locked --extra "$EXTRA" --no-emit-project' in step["run"]
    assert "pip install --require-hashes -r" in step["run"]
    assert "pip install --no-deps -e ." in step["run"]


@pytest.mark.parametrize("workflow", WORKFLOWS, ids=lambda path: path.name)
def test_no_workflow_resolves_the_apps_packages_itself(workflow):
    jobs = yaml.safe_load(workflow.read_text(encoding="utf-8"))["jobs"]
    runs = [step.get("run", "") for job in jobs.values() for step in job.get("steps", [])]

    assert not [run for run in runs if re.search(r"""pip install[^\n]*\s["']?\.(\[|["']?(\s|$))""", run)]


def test_the_required_lint_check_fails_on_a_stale_lock():
    jobs = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))["jobs"]

    assert any("uv lock --check" in step.get("run", "") for step in jobs["lint"]["steps"])


def test_dependabot_updates_the_lock():
    updates = yaml.safe_load((ROOT / ".github" / "dependabot.yml").read_text(encoding="utf-8"))["updates"]
    [app] = [u for u in updates if u["package-ecosystem"] in ("pip", "uv")]

    assert (app["package-ecosystem"], app["directory"]) == ("uv", "/")
    # Without it only the packages pyproject.toml names are proposed, and the ones they bring in never move.
    assert app["allow"] == [{"dependency-type": "all"}]
