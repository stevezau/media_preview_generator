"""nodes/macos/_common.sh works when sourced by the installers, whose globals are often readonly.

A function's ``local`` of a name the caller made readonly aborts the install, so every top-level name of both
installers is declared readonly here before the helpers run.
"""

from __future__ import annotations

import os
import plistlib
import re
import socket
import subprocess

import pytest

from tests.nodes.macos_sh import MACOS, needs_bash, run_bash

INSTALLERS = ("install.sh", "install-worker.sh", "uninstall.sh", "uninstall-worker.sh")

pytestmark = needs_bash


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
        "Paste both into the app: Settings \u2192 Nodes \u2192 Add node \u2192 Connect by address instead.",
    ]


def test_port_busy_sees_a_listener():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        assert _run(f"source ./_common.sh\nport_busy {port}").returncode == 0
    assert _run(f"source ./_common.sh\nport_busy {port}").returncode == 1


# socketfilterfw stands in as a function named by its path (bash 3.2 allows that). Writing the program to the
# "listed" file makes --listapps show it the way macOS does: "N : <path> " then an indented state line.
_FIREWALL_STUBS = """source ./_common.sh
sudo() {{ "$@"; }}
/usr/libexec/ApplicationFirewall/socketfilterfw() {{
    case "$1" in
        --add) {say}echo "add says hello"; {add} ;;
        --unblockapp) {say}echo "unblock says hello"; {unblock} ;;
        --listapps)
            echo "ALF: total number of apps = 2 "
            echo
            echo "1 : /usr/bin/other "
            printf ' \t (Allow incoming connections) \n'
            [[ ! -e "{listed}" ]] || {{ echo "2 : $(cat "{listed}") "; printf ' \t (Allow incoming connections) \n'; }} ;;
    esac
}}
"""

_PROGRAM = "/Users/me/Library/Application Support/Media Preview Generator/env/bin/python3.12"
_LIST_IT = 'echo "$2" > "{listed}"'


def _allow(tmp_path, add: str, unblock: str = "true", *, says: bool = True) -> subprocess.CompletedProcess[str]:
    listed = (tmp_path / "listed").as_posix()
    say = "" if says else ": "  # ":" turns the stub's echo into a no-op
    stubs = _FIREWALL_STUBS.format(add=add.format(listed=listed), unblock=unblock, listed=listed, say=say)
    script = f'set -euo pipefail\n{stubs}if allow_through_firewall "{_PROGRAM}"; then echo added; else echo missing; fi'
    return _run(script)


def test_allow_through_firewall_is_quiet_when_the_entry_appears(tmp_path):
    result = _allow(tmp_path, _LIST_IT)
    assert result.returncode == 0, result.stderr
    assert result.stdout == "Allowing the node through the macOS firewall (asks for your password once).\nadded\n"
    assert result.stderr == ""


@pytest.mark.parametrize(
    ("add", "unblock", "reason", "said"),
    [
        ("true", "true", "it isn't in the firewall's list afterwards", ["add says hello", "unblock says hello"]),
        ("false", "true", "socketfilterfw failed", ["add says hello"]),
        (_LIST_IT + "; false", "true", "socketfilterfw failed", ["add says hello"]),
        (_LIST_IT, "false", "socketfilterfw failed", ["add says hello", "unblock says hello"]),
    ],
    ids=["add-exits-0-unlisted", "add-fails", "add-fails-but-listed", "unblock-fails"],
)
def test_allow_through_firewall_warns_and_fails_when_the_entry_is_not_set(tmp_path, add, unblock, reason, said):
    result = _allow(tmp_path, add, unblock)
    assert result.returncode == 0, result.stderr
    assert result.stdout.endswith("\nmissing\n")
    assert result.stderr.splitlines() == [
        f"Warning: couldn't add {_PROGRAM} to the macOS firewall: {reason}.",
        "Add it by hand in System Settings \u2192 Network \u2192 Firewall \u2192 Options: click + and choose that file.",
        "Other machines may not reach the node until then.",
        "socketfilterfw said:",
        *said,
    ]


def test_allow_through_firewall_warns_when_a_silent_add_leaves_no_entry(tmp_path):
    # What a real Mac did: both commands exit 0, print nothing, and --listapps doesn't show the program.
    result = _allow(tmp_path, "true", says=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.endswith("\nmissing\n")
    assert result.stderr.splitlines() == [
        f"Warning: couldn't add {_PROGRAM} to the macOS firewall: it isn't in the firewall's list afterwards.",
        "Add it by hand in System Settings → Network → Firewall → Options: click + and choose that file.",
        "Other machines may not reach the node until then.",
    ]


@pytest.mark.parametrize("set_", [True, False], ids=["asked", "not-asked"])
def test_fail_also_writes_its_message_to_the_failure_file_when_asked(tmp_path, set_):
    env = {**os.environ, "MPG_FAILURE_FILE": str(tmp_path / "failure") if set_ else ""}
    result = run_bash('set -euo pipefail\nsource ./_common.sh\nfail "No disk" "space."', env=env)
    assert (result.returncode, result.stderr) == (1, "No disk space.\n")
    assert (tmp_path / "failure").exists() == set_
    if set_:
        assert (tmp_path / "failure").read_text() == "No disk space.\n"


def test_a_failure_file_that_cant_be_written_changes_nothing(tmp_path):
    env = {**os.environ, "MPG_FAILURE_FILE": str(tmp_path / "missing" / "failure")}
    result = run_bash('set -euo pipefail\nsource ./_common.sh\nfail "No disk space."', env=env)
    assert (result.returncode, result.stderr) == (1, "No disk space.\n")


@pytest.mark.parametrize(
    ("installed", "other", "first_free", "chosen"),
    [
        ("", "", 9494, "9494"),
        ("", "", 9496, "9496"),
        ("9500", "", 9494, "9500"),
        ("9500", "", 9600, "9500"),
        ("Could not extract value", "", 9495, "9495"),
        # The Mac's other node is stopped, so nothing listens on its port.
        ("", "9494", 9494, "9495"),
        ("", "9496", 9496, "9497"),
    ],
)
def test_default_port_keeps_the_nodes_port_or_takes_the_first_free_one(installed, other, first_free, chosen):
    # 9500 busy is the node itself: it still runs while the installer picks.
    result = _run(
        f'source ./_common.sh\nport_busy() {{ (( $1 < {first_free} )); }}\ndefault_port "{installed}" "{other}"',
    )
    assert (result.returncode, result.stdout) == (0, f"{chosen}\n")


def test_default_port_says_when_every_port_it_tries_is_taken():
    result = _run(
        'set -euo pipefail\nsource ./_common.sh\nport_busy() { true; }\nport="$(default_port "" "")"\necho reached'
    )
    assert result.returncode != 0
    assert result.stdout == ""
    assert "Pass --port" in result.stderr
