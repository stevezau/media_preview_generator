"""nodes/macos/uninstall.sh run in bash, with stand-ins for the macOS commands."""

from __future__ import annotations

import shutil
import subprocess
import sys

import pytest

from tests.nodes.macos_sh import MACOS

pytestmark = pytest.mark.skipif(sys.platform == "win32" or shutil.which("bash") is None, reason="needs a POSIX bash")


def _run(home, *, uid: str = "501"):
    support = home / "Library" / "Application Support" / "MediaPreviewGenerator"
    exe = support / "PlexDbNode" / "PlexDbNode"
    # More lines after the match than a pipe holds: a grep -q would close it early and fail the pipeline.
    script = f"""
uname() {{ case "$1" in -s) echo Darwin;; -m) echo arm64;; esac; }}
id() {{ [[ "$1" == -u ]] && echo {uid}; }}
launchctl() {{ return 1; }}
sudo() {{ echo "sudo $2 $3" >>"{home}/sudo.log"; }}
/usr/libexec/ApplicationFirewall/socketfilterfw() {{ echo "1 : {exe} "; seq 1 100000; }}
export HOME="{home}"
source "$0"
"""
    bash = "/bin/bash" if sys.platform == "darwin" else "bash"
    return subprocess.run([bash, "-c", script, "./uninstall.sh"], capture_output=True, text=True, cwd=MACOS), exe


def _install(home):
    program = home / "Library" / "Application Support" / "MediaPreviewGenerator" / "PlexDbNode" / "PlexDbNode"
    program.parent.mkdir(parents=True)
    program.write_text("node")
    return program


def test_as_root_it_refuses_and_removes_nothing(tmp_path):
    program = _install(tmp_path)

    result, _ = _run(tmp_path, uid="0")

    assert result.returncode != 0
    assert result.stderr == "Run this as the macOS user who runs the node, without sudo.\n"
    assert program.exists()


def test_it_removes_the_program_and_its_firewall_entry(tmp_path):
    program = _install(tmp_path)

    result, exe = _run(tmp_path)

    assert result.returncode == 0, result.stderr
    assert not program.parent.exists()
    assert (tmp_path / "sudo.log").read_text() == f"sudo --remove {exe}\n"


def test_every_script_that_uses_the_helpers_checks_the_mac_first():
    texts = {path.name: path.read_text(encoding="utf-8") for path in MACOS.glob("*.sh")}
    users = {name: text for name, text in texts.items() if '/_common.sh"' in text}

    assert "uninstall.sh" in users
    assert [name for name, text in users.items() if "\nrequire_mac " not in text] == []
