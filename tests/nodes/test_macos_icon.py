"""The menu bar icon in the macOS installers: nothing about it may stop a node, and it stays while a node does."""

from __future__ import annotations

import plistlib
from pathlib import Path

import pytest

from media_preview_generator import job_kinds
from media_preview_generator.nodes import protocol
from tests.nodes.macos_sh import MACOS, function_source, needs_bash, run_bash

APP = "Applications/Media Preview Node.app"
AGENT = "Library/LaunchAgents/dev.mediapreviewgenerator.nodeicon.plist"


def _stubs(home: Path, *, bootstrap: str = "true", signature: str = "true") -> str:
    """macOS as far as the icon helpers use it. A "zip" is a folder, and ditto copies it."""
    return f"""set -euo pipefail
export HOME="{home}"
id() {{ echo 501; }}
ditto() {{ cp -R "$3/." "$4"; }}
codesign() {{ {signature}; }}
plutil() {{ :; }}
xattr() {{ :; }}
launchctl() {{
    echo "$*" >>"{home}/launchctl.log"
    case "$1" in
        print) return 1 ;;
        bootstrap) {bootstrap} ;;
    esac
}}
source ./_common.sh
"""


def _download(root: Path, version: str, build: str = "") -> Path:
    program = root / f"zip-{version}" / "Media Preview Node.app" / "Contents" / "MacOS" / "MediaPreviewNode"
    program.parent.mkdir(parents=True)
    program.write_text(f"{version} {build}".strip())
    program.chmod(0o755)
    return root / f"zip-{version}"


def _installed(home: Path) -> str:
    return (home / APP / "Contents" / "MacOS" / "MediaPreviewNode").read_text()


def _install(home: Path, download: Path, **stubs: str) -> str:
    script = _stubs(home, **stubs) + f'if install_icon "{download}"; then echo added; else echo failed; fi'
    result = run_bash(script)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


@needs_bash
def test_launchd_runs_the_bundles_own_program(tmp_path):
    assert _install(tmp_path, _download(tmp_path, "new")) == "added"

    agent = plistlib.loads((tmp_path / AGENT).read_bytes())
    assert agent == {
        "Label": "dev.mediapreviewgenerator.nodeicon",
        "ProgramArguments": [str(tmp_path / APP / "Contents" / "MacOS" / "MediaPreviewNode")],
        "WorkingDirectory": str(tmp_path),
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": 30,
        "ProcessType": "Interactive",
        "LimitLoadToSessionType": "Aqua",
        "AssociatedBundleIdentifiers": "dev.mediapreviewgenerator.nodeicon",
    }
    assert _installed(tmp_path) == "new"
    assert f"bootstrap gui/501 {tmp_path / AGENT}" in (tmp_path / "launchctl.log").read_text()


@needs_bash
@pytest.mark.parametrize("broken", ["no-program", "bad-signature", "launchd-refuses"])
def test_a_failed_first_install_leaves_nothing_and_goes_on(tmp_path, broken):
    download = _download(tmp_path, "new")
    if broken == "no-program":
        (download / "Media Preview Node.app" / "Contents" / "MacOS" / "MediaPreviewNode").unlink()
    stubs = {"bad-signature": {"signature": "false"}, "launchd-refuses": {"bootstrap": "return 1"}}.get(broken, {})

    assert _install(tmp_path, download, **stubs) == "failed"
    assert not (tmp_path / APP).exists()
    assert not (tmp_path / AGENT).exists()


@needs_bash
def test_an_update_that_launchd_refuses_puts_the_old_icon_back(tmp_path):
    assert _install(tmp_path, _download(tmp_path, "old")) == "added"
    old_agent = (tmp_path / AGENT).read_bytes()
    once = f'if [[ ! -e "{tmp_path}/refused" ]]; then : >"{tmp_path}/refused"; return 1; fi'

    assert _install(tmp_path, _download(tmp_path, "new"), bootstrap=once) == "failed"
    assert _installed(tmp_path) == "old"
    assert (tmp_path / AGENT).read_bytes() == old_agent
    assert (tmp_path / "launchctl.log").read_text().splitlines()[-1].startswith("bootstrap ")


@needs_bash
@pytest.mark.parametrize("other_installed", [True, False])
def test_uninstalling_keeps_the_icon_for_the_other_node(tmp_path, other_installed):
    assert _install(tmp_path, _download(tmp_path, "new")) == "added"
    other = tmp_path / "other.plist"
    if other_installed:
        other.write_text("")

    result = run_bash(_stubs(tmp_path) + f'remove_icon_unless "{other}"')

    assert result.returncode == 0, result.stderr
    assert (tmp_path / APP).exists() is other_installed
    assert (tmp_path / AGENT).exists() is other_installed


@needs_bash
@pytest.mark.parametrize(
    ("installed", "new", "kept"),
    [
        ("5.9.0", "5.8.0", "5.9.0 first"),
        ("5.10.0", "5.9.9", "5.10.0 first"),
        ("5.8.0", "5.8.0", "5.8.0 second"),
        ("5.8.0", "5.9.0", "5.9.0 second"),
    ],
)
def test_an_older_icon_never_replaces_a_newer_one(tmp_path, installed, new, kept):
    # The stand-in plutil reads the version from the stand-in program: its first word.
    program = '"${6%/Info.plist}/MacOS/MediaPreviewNode"'
    plutil = f'plutil() {{ if [[ "$1" == -extract ]]; then cut -d" " -f1 {program}; fi; }}\n'
    assert _install(tmp_path, _download(tmp_path / "a", installed, "first")) == "added"
    download = _download(tmp_path / "b", new, "second")

    script = _stubs(tmp_path) + plutil + f'install_icon "{download}" && echo added'
    result = run_bash(script)

    assert result.returncode == 0, result.stderr
    assert result.stdout == "added\n"
    assert _installed(tmp_path) == kept


@pytest.mark.parametrize(
    ("script", "variable", "other"),
    [
        ("uninstall.sh", "worker_agent", "dev.mediapreviewgenerator.workernode.plist"),
        ("uninstall-worker.sh", "database_agent", "dev.mediapreviewgenerator.plexdbnode.plist"),
    ],
)
def test_each_uninstaller_asks_after_the_other_node(script, variable, other):
    common = (MACOS / "_common.sh").read_text(encoding="utf-8")
    text = (MACOS / script).read_text(encoding="utf-8")

    assert f'readonly {variable}="${{HOME:-}}/Library/LaunchAgents/{other}"\n' in common
    assert f'\nremove_icon_unless "${variable}"\n' in text


@needs_bash
@pytest.mark.parametrize(
    ("download", "install", "said"),
    [
        ("true", "true", "Added Media Preview Node to the menu bar."),
        ("echo 000; return 7", "true", "To add it, run the installer again."),
        ("echo 404; return 22", "true", "Version 5.8.0 has no menu bar icon. The node runs without it."),
        ("true", "false", "Couldn't add the menu bar icon. The node runs without it."),
    ],
    ids=["added", "download-fails", "release-without-it", "install-fails"],
)
def test_the_worker_install_never_fails_over_the_icon(tmp_path, download, install, said):
    result = run_bash(f"""set -euo pipefail
repo=example/app
version=5.8.0
icon_zip_name=icon.zip
src_dir="{tmp_path}"
download() {{ echo "$*" >"{tmp_path}/asked"; {download}; }}
install_icon() {{ {install}; }}
{function_source(MACOS / "install-worker.sh", "add_icon")}
add_icon
echo "node installed"
""")

    assert result.returncode == 0, result.stderr
    assert said in result.stdout + result.stderr
    assert result.stdout.endswith("node installed\n")
    assert (tmp_path / "asked").read_text().split() == [
        "120",
        "-o",
        str(tmp_path / "icon.zip"),
        "-w",
        "%{http_code}",
        "https://github.com/example/app/releases/download/5.8.0/icon.zip",
    ]


def test_the_menu_names_every_op_as_the_app_names_its_job_kind():
    source = MACOS / "icon" / "Sources" / "NodeIconCore" / "Presentation.swift"
    lines = source.read_text(encoding="utf-8").splitlines()
    ops = [value for name, value in vars(protocol).items() if name.startswith("OP_")]
    kinds = {
        "preview": job_kinds.JOB_KIND_PREVIEWS,
        "loudness": job_kinds.JOB_KIND_LOUDNESS,
        "voice": job_kinds.JOB_KIND_VOICE,
        "intro": job_kinds.JOB_KIND_INTRO_CREDITS,
        "credits": job_kinds.JOB_KIND_INTRO_CREDITS,
    }

    assert ops
    for op in ops:
        label = job_kinds.JOB_KIND_LABELS[kinds[op.split(".")[0]]]
        assert any(f'"{op}"' in line and f'return "{label}"' in line for line in lines), op
