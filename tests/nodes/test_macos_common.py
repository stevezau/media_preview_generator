"""nodes/macos/_common.sh works when sourced by the installers, whose globals are often readonly.

A function's ``local`` of a name the caller made readonly aborts the install, so every top-level name of both
installers is declared readonly here before the helpers run.
"""

from __future__ import annotations

import plistlib
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
MACOS = ROOT / "nodes" / "macos"
INSTALLERS = ("install.sh", "install-worker.sh")

# On Windows "bash" may be WSL's, which can't see this checkout; Linux and macOS CI run these.
pytestmark = pytest.mark.skipif(sys.platform == "win32" or shutil.which("bash") is None, reason="needs a POSIX bash")


def _installer_globals() -> set[str]:
    """Every name either installer assigns at the top level."""
    names: set[str] = set()
    for installer in INSTALLERS:
        text = (MACOS / installer).read_text(encoding="utf-8")
        names |= set(re.findall(r"^(?:readonly )?([A-Za-z_][A-Za-z0-9_]*)=", text, re.M))
    return names


def _run(script: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, cwd=MACOS, check=False)


def test_the_installers_globals_are_found():
    names = _installer_globals()
    assert {"label", "agent", "install_dir", "port", "version", "here"} <= names


def test_the_helpers_run_with_every_installer_global_readonly(tmp_path):
    readonly = "\n".join(f"readonly {name}=caller-{name}" for name in sorted(_installer_globals()))
    plist = tmp_path / "agent.plist"
    script = f"""set -euo pipefail
{readonly}
source ./_common.sh
require_port 9494
plist_env_entry KEY "a&b" >/dev/null
write_agent "{plist.as_posix()}" dev.example.agent "/work dir" Standard \\
    "    <key>Nice</key><integer>10</integer>" /bin/prog --flag "a<b"
route() {{ echo "  interface: en0"; }}
ipconfig() {{ echo 192.0.2.10; }}
lan_address
echo done
"""
    result = _run(script)
    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["192.0.2.10", "done"]
    agent = plistlib.loads(plist.read_bytes())
    assert agent["Label"] == "dev.example.agent"
    assert agent["ProgramArguments"] == ["/bin/prog", "--flag", "a<b"]
    assert agent["WorkingDirectory"] == "/work dir"
    assert agent["Nice"] == 10


def test_a_bad_port_fails_the_install():
    result = _run("set -euo pipefail\nsource ./_common.sh\nrequire_port 70000\necho reached")
    assert result.returncode != 0
    assert "reached" not in result.stdout
