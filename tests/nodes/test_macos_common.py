"""nodes/macos/_common.sh works when sourced by the installers, whose globals are often readonly.

A function's ``local`` of a name the caller made readonly aborts the install, so every top-level name of both
installers is declared readonly here before the helpers run.
"""

from __future__ import annotations

import plistlib
import re
import shutil
import socket
import subprocess
import sys

import pytest

from tests.nodes.macos_sh import MACOS, run_bash

INSTALLERS = ("install.sh", "install-worker.sh", "uninstall-worker.sh")

# On Windows "bash" may be WSL's, which can't see this checkout; Linux and macOS CI run these.
pytestmark = pytest.mark.skipif(sys.platform == "win32" or shutil.which("bash") is None, reason="needs a POSIX bash")


def _installer_globals() -> set[str]:
    """Every name either installer assigns at the top level."""
    names: set[str] = set()
    for installer in INSTALLERS:
        text = (MACOS / installer).read_text(encoding="utf-8")
        names |= set(re.findall(r"^(?:readonly )?([A-Za-z_][A-Za-z0-9_]*)=", text, re.M))
    return names


_run = run_bash


def test_the_installers_globals_are_found():
    names = _installer_globals()
    assert {"label", "agent", "install_dir", "port", "version", "here", "old_port"} <= names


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


def _stubs(system: str = "Darwin", machine: str = "arm64", uid: str = "501") -> str:
    return (
        f'uname() {{ case "$1" in -s) echo {system};; -m) echo {machine};; esac; }}\n'
        f'id() {{ [[ "$1" == -u ]] && echo {uid}; }}\n'
    )


def test_require_mac_refuses_root():
    result = _run(_stubs(uid="0") + 'source ./_common.sh\nrequire_mac "not a Mac" node "no root"\necho reached')
    assert result.returncode != 0
    assert result.stderr == "no root\n"
    assert "reached" not in result.stdout


@pytest.mark.parametrize(
    ("system", "machine", "message"),
    [
        ("Linux", "x86_64", "not a Mac"),
        ("Darwin", "x86_64", "The macOS worker node runs on Apple silicon Macs only (this Mac is x86_64)."),
    ],
)
def test_require_mac_refuses_other_systems(system, machine, message):
    script = _stubs(system, machine) + 'source ./_common.sh\nrequire_mac "not a Mac" "worker node" "no root"'
    result = _run(script)
    assert result.returncode != 0
    assert result.stderr == message + "\n"


def test_require_mac_passes_on_an_arm_mac_user():
    result = _run(_stubs() + 'source ./_common.sh\nrequire_mac "not a Mac" node "no root"\necho reached')
    assert result.returncode == 0, result.stderr
    assert result.stdout == "reached\n"


_WRITERS = r"^\s*(mkdir|rm|cp|mv|chmod|launchctl|bootout_agent|write_agent|load_agent|sudo|stop_agent)\b"


@pytest.mark.parametrize("script", INSTALLERS)
def test_every_script_calls_require_mac_before_it_writes(script):
    text = (MACOS / script).read_text(encoding="utf-8")
    top_level = re.sub(r"^[A-Za-z_]\w*\(\) \{\n.*?^\}\n", "", text, flags=re.M | re.S)
    check = top_level.index("require_mac ")
    first_write = re.search(_WRITERS, top_level, re.M)
    assert first_write, "no write found; update the pattern"
    assert check < first_write.start(), f"{script} writes ({first_write.group(1)}) before it calls require_mac"


@pytest.mark.parametrize("value", ["9494", "010", "08", "09", "65535", "1"])
def test_require_port_accepts_a_decimal_port(value):
    result = _run(f"source ./_common.sh\nrequire_port {value}\necho $((10#{value}))")
    assert result.returncode == 0, result.stderr
    assert result.stdout == f"{int(value)}\n"


@pytest.mark.parametrize("value", ["0", "000", "65536", "abc", "", "1e3", "-1", "999999999999999999999"])
def test_require_port_refuses_a_bad_port(value):
    result = _run(f'source ./_common.sh\nrequire_port "{value}"\necho reached')
    assert result.returncode != 0
    assert result.stderr == "--port must be a number from 1 to 65535.\n"
    assert "reached" not in result.stdout


@pytest.mark.parametrize("what", ["worker node", "Plex database node"])
def test_print_connection_shows_address_and_key(what):
    script = f"""source ./_common.sh
route() {{ echo "  interface: en0"; }}
ipconfig() {{ echo 192.0.2.10; }}
print_connection "{what}" 9494 secret-key
"""
    result = _run(script)
    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    assert lines[0] == ""
    assert lines[1].startswith(f"The {what} is running and starts at every login of ")
    assert lines[2:] == [
        "  Address: http://192.0.2.10:9494",
        "  Key:     secret-key",
        "Paste both into the app: Settings \u2192 Nodes \u2192 Add node.",
    ]


def test_port_busy_sees_a_listener():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        assert _run(f"source ./_common.sh\nport_busy {port}").returncode == 0
    assert _run(f"source ./_common.sh\nport_busy {port}").returncode == 1


# socketfilterfw stands in as a function named by its path; a file in "listed" makes --listapps show the program.
_FIREWALL_STUBS = """source ./_common.sh
sudo() {{ "$@"; }}
/usr/libexec/ApplicationFirewall/socketfilterfw() {{
    case "$1" in
        --add) echo "add says hello"; {add} ;;
        --unblockapp) echo "unblock says hello" ;;
        --listapps) [[ ! -e "{listed}" ]] || echo "ALF: $(cat "{listed}")" ;;
    esac
}}
"""


def _allow(tmp_path, add: str) -> subprocess.CompletedProcess[str]:
    listed = (tmp_path / "listed").as_posix()
    stubs = _FIREWALL_STUBS.format(add=add.format(listed=listed), listed=listed)
    return _run(f"set -euo pipefail\n{stubs}allow_through_firewall /env/bin/python3.12\necho reached")


def test_allow_through_firewall_is_quiet_when_the_entry_appears(tmp_path):
    result = _allow(tmp_path, 'echo /env/bin/python3.12 > "{listed}"')
    assert result.returncode == 0, result.stderr
    assert result.stdout == "Allowing the node through the macOS firewall (asks for your password once).\nreached\n"
    assert result.stderr == ""


@pytest.mark.parametrize("add", ["true", "false"], ids=["add-exits-0", "add-fails"])
def test_allow_through_firewall_warns_when_the_entry_is_missing(tmp_path, add):
    result = _allow(tmp_path, add)
    assert result.returncode == 0, result.stderr
    assert result.stdout.endswith("reached\n")
    assert "add says hello" in result.stderr
    assert "couldn't add /env/bin/python3.12 to the macOS firewall" in result.stderr
    assert "System Settings \u2192 Network \u2192 Firewall \u2192 Options" in result.stderr
    assert "Other machines may not reach the node until then." in result.stderr
