"""uv.lock is the one list of Python package versions: the image, CI and Dependabot use it, and CI fails on drift.

What builds a release (uv, setuptools, ...) is locked by hash in docker/build-requirements.txt.
The macOS worker installer's use of uv.lock is tested in tests/nodes/test_macos_lock.py.
"""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

import pytest
import yaml
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

from tests.helpers.pins import pins

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.tooling

WORKFLOWS = sorted((ROOT / ".github" / "workflows").glob("*.yml"))
ACTION = ROOT / ".github" / "actions" / "install-app" / "action.yml"
BUILD_LOCK = ROOT / "docker" / "build-requirements.txt"
PYPROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
PLUGINS = {
    "emby/MediaPreviewBridge.Emby.csproj": ("EmbyAbi", ["4.9", "4.10", "4.11"]),
    "jellyfin/Jellyfin.Plugin.MediaPreviewBridge.csproj": ("JellyfinAbi", ["10.11", "12.0"]),
}
DOCKERFILES = [ROOT / "Dockerfile", ROOT / "nodes" / "plex-db" / "Dockerfile"]


def _publishing_steps() -> list[tuple[str, list[dict]]]:
    """The steps of every job that builds what gets published."""
    found = []
    for workflow in WORKFLOWS:
        for name, job in yaml.safe_load(workflow.read_text(encoding="utf-8"))["jobs"].items():
            steps = job.get("steps", [])
            logs_in = any(step.get("uses", "").startswith("docker/login-action@") for step in steps)
            if logs_in or workflow.name == "marker-agent.yml":
                found.append((f"{workflow.name}:{name}", steps))
    return found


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
    # A new uv minor version needs the build lock raised by hand, which must not hold back the week's other updates.
    assert app["groups"]["python-minor-patch"]["exclude-patterns"] == ["uv"]
    # Raising a package there alone would leave the Windows and macOS node locks behind.
    assert app["exclude-paths"] == ["docker/**"]


def test_the_image_builds_with_a_uv_that_reads_the_lock_the_dev_extras_uv_writes():
    """The same minor version: Dependabot raises the pin about weekly, and not this lock."""
    [pin] = [r for r in PYPROJECT["project"]["optional-dependencies"]["dev"] if r.startswith("uv==")]

    assert pins(BUILD_LOCK)["uv"].split(".")[:2] == pin.removeprefix("uv==").split(".")[:2]


@pytest.mark.parametrize("entry", PYPROJECT["build-system"]["requires"])
def test_the_build_lock_has_what_building_the_app_requires(entry):
    wanted = Requirement(entry)
    version = pins(BUILD_LOCK).get(canonicalize_name(wanted.name))

    assert version, f"{wanted.name} is in [build-system] requires but not in {BUILD_LOCK.name}"
    assert wanted.specifier.contains(version), f"{BUILD_LOCK.name} has {wanted.name}=={version}, not {entry}"


@pytest.mark.parametrize("path", DOCKERFILES, ids=["app", "plex-db"])
def test_an_image_builds_our_wheel_only_with_the_locked_build_tools(path):
    lines = path.read_text(encoding="utf-8").splitlines()
    text = "\n".join(lines)
    wheels = [line for line in lines if re.search(r"pip3? wheel ", line) and not line.startswith("#")]
    app = [line for line in wheels if re.search(r"\s\.(;|$)", line)]

    assert "COPY docker/build-requirements.txt ./" in text
    assert re.search(r"pip3? install [^\n]*--only-binary=:all: --require-hashes -r build-requirements\.txt", text)
    assert app and all("--no-build-isolation" in line for line in app), app
    # A dependency published only as an sdist would fetch its build backend without a hash.
    assert all("--only-binary=:all:" in line for line in wheels if line not in app), wheels


def test_no_job_that_builds_a_release_installs_a_package_without_a_hash():
    jobs = _publishing_steps()
    assert {"ci.yml:build", "marker-agent.yml:resolve"} <= {name for name, _ in jobs}
    unhashed = [
        (name, line.strip())
        for name, steps in jobs
        for step in steps
        for line in step.get("run", "").splitlines()
        if re.search(r"""\b(pip3?|npm)["']? (install|i)\b""", line) and "--require-hashes" not in line
    ]

    assert unhashed == []


def test_the_image_version_is_worked_out_before_any_credentials_exist():
    jobs = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))["jobs"]
    steps = jobs["build"]["steps"]
    [version] = [i for i, step in enumerate(steps) if step.get("id") == "pkgver"]
    later = [
        i
        for i, step in enumerate(steps)
        if step.get("uses", "").startswith(("docker/login-action@", "./.github/actions/setup-buildx"))
    ]

    assert len(later) == 2
    assert version < min(later)


@pytest.mark.parametrize(
    ("script", "variable"), [("windows/build.ps1", "$Locked"), ("macos/build.sh", '"${locked[@]}"')]
)
def test_a_node_build_installs_only_hash_locked_packages(script, variable):
    lines = (ROOT / "nodes" / script).read_text(encoding="utf-8").splitlines()
    platform = script.split("/")[0]
    [defined] = [line for line in lines if line.startswith(("$Locked =", "locked=("))]
    uses_pip = re.compile(r"""\$Pip\b|\$Locked\b|\$\{(pip|locked)\[@\]\}|\bpip["']?,? ["']?install\b""")
    # Every line that installs, whatever it installs; the first two only name the command.
    installs = [
        line for line in lines if uses_pip.search(line) and not re.match(r"(\$Pip|\$Locked) =|(pip|locked)=\(", line)
    ]

    assert "--require-hashes" in defined and "--only-binary=:all:" in defined
    [node, tools, own] = installs
    assert variable in node and f"requirements-{platform}.lock.txt" in node
    assert variable in tools and "build-requirements.txt" in tools
    assert "--no-deps" in own and "--no-build-isolation" in own


@pytest.mark.parametrize("project", PLUGINS)
def test_a_plugin_build_on_github_takes_only_packages_whose_hash_is_locked(project):
    path = ROOT / "plugins" / project
    abi, versions = PLUGINS[project]
    text = path.read_text(encoding="utf-8")

    assert "<RestorePackagesWithLockFile>true</RestorePackagesWithLockFile>" in text
    assert f"<NuGetLockFilePath>$(MSBuildProjectDirectory)/packages.$({abi}).lock.json</NuGetLockFilePath>" in text
    assert """<RestoreLockedMode Condition="'$(CI)' == 'true'">true</RestoreLockedMode>""" in text
    assert sorted(lock.name for lock in path.parent.glob("packages.*.lock.json")) == sorted(
        f"packages.{version}.lock.json" for version in versions
    )
    for lock in path.parent.glob("packages.*.lock.json"):
        for packages in json.loads(lock.read_text(encoding="utf-8"))["dependencies"].values():
            assert packages and all(package.get("contentHash") for package in packages.values()), lock.name
