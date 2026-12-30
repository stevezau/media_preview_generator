"""install-worker.sh with --app: what it checks before downloading, what goes into the login item, and how it ends."""

from __future__ import annotations

import errno
import json
import os
import plistlib
import socket
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

import pytest
from filelock import FileLock

from media_preview_generator.nodes.server import identity
from media_preview_generator.nodes.server.link import LinkRunner
from tests.helpers.waiting import wait_for
from tests.nodes.macos_sh import BASH_TIMEOUT_S, MACOS, function_source, needs_bash, run_bash
from tests.nodes.stand_in_app import StandInApp

INSTALLER = MACOS / "install-worker.sh"
TEXT = INSTALLER.read_text(encoding="utf-8")
CODE = "K7QF-29XM"
BUILD = "0123456789abcdef" * 2 + "01234567"
APP = "http://192.0.2.10:8080"
WORKER_NODE = "dev.mediapreviewgenerator.workernode"
DATABASE_NODE = "dev.mediapreviewgenerator.plexdbnode"

pytestmark = needs_bash

# plutil -extract <key path> raw -o - <file>, for a plist or a JSON file, failing like it for a missing key.
PLUTIL = f"""#!{sys.executable}
import json, plistlib, sys
key, path = sys.argv[2], sys.argv[-1]
try:
    data = open(path, "rb").read()
    value = json.loads(data) if data.lstrip().startswith(b"{{") else plistlib.loads(data)
    for part in key.split("."):
        value = value[int(part) if isinstance(value, list) else part]
except Exception:
    print("Could not extract value")
    sys.exit(1)
print(value)
"""


def _stub(folder: Path, name: str, body: str) -> None:
    folder.mkdir(exist_ok=True)
    path = folder / name
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


@pytest.fixture
def mac(tmp_path):
    """A Mac as far as the installer's first checks: HOME, and stubs that log any download."""
    stubs = tmp_path / "bin"
    _stub(stubs, "uname", '#!/bin/sh\n[ "$1" = -s ] && echo Darwin || echo arm64\n')
    _stub(stubs, "id", '#!/bin/sh\n[ "$1" = -u ] && echo 501 || echo tester\n')
    _stub(stubs, "sw_vers", "#!/bin/sh\necho 15.1\n")
    _stub(stubs, "shasum", '#!/bin/sh\nshift 2\nexec sha256sum "$@"\n')
    _stub(stubs, "plutil", PLUTIL)
    # Never the real one: on a developer's Mac the installer would stop that Mac's own node.
    _stub(stubs, "launchctl", "#!/bin/sh\nexit 1\n")
    _stub(stubs, "curl", f'#!/bin/sh\necho "$@" >>"{tmp_path}/downloads"\nexit 1\n')
    (tmp_path / "home").mkdir()
    return tmp_path


def _run_installer(mac: Path, script: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "HOME": str(mac / "home"), "PATH": f"{mac / 'bin'}:{os.environ['PATH']}"}
    return subprocess.run(
        ["bash", str(script), *args],
        capture_output=True,
        text=True,
        env=env,
        check=False,
        timeout=BASH_TIMEOUT_S,
    )


def _install(mac: Path, *args: str, version: str = "99.0.0") -> subprocess.CompletedProcess[str]:
    return _run_installer(mac, INSTALLER, "--version", version, *args)


def _refused(mac: Path, result: subprocess.CompletedProcess[str], message: str) -> None:
    assert result.returncode == 1
    assert message in result.stderr
    assert "K7QF" not in result.stdout + result.stderr
    assert not (mac / "downloads").exists()
    assert not (mac / "home" / "Library").exists()


@pytest.fixture
def port_9494_taken():
    """Something listens on 9494, as a Plex database node on the same Mac does (or already did on this host).

    The tests that use it take turns: a parallel one that found the port taken would lose it halfway.
    """
    with FileLock(Path(tempfile.gettempdir()) / "mpg-tests-port-9494.lock"), socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            listener.bind(("127.0.0.1", 9494))
            listener.listen()
        except OSError as exc:
            assert exc.errno == errno.EADDRINUSE
        yield


def _agent(mac: Path, label: str, content: dict) -> None:
    folder = mac / "home/Library/LaunchAgents"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{label}.plist").write_bytes(plistlib.dumps(content))


def _install_database_node(mac: Path) -> tuple[list[str], str]:
    """The command in the login item install.sh writes, and what it said."""
    build = mac / "PlexDbNode"
    _stub(build, "PlexDbNode", "#!/bin/sh\nexit 0\n")
    (build / "_internal").mkdir()
    result = _run_installer(mac, MACOS / "install.sh", "--source", str(build), "--no-icon")
    assert "is in use" not in result.stderr
    # The login item is written before the first step that needs a real Mac.
    command = plistlib.loads((mac / f"home/Library/LaunchAgents/{DATABASE_NODE}.plist").read_bytes())[
        "ProgramArguments"
    ]
    program = mac / "home/Library/Application Support/MediaPreviewGenerator/PlexDbNode/PlexDbNode"
    assert command[0] == str(program), result.stderr
    return command, result.stderr


@pytest.mark.parametrize("installed_port", [None, "9500"], ids=["a first install", "an update"])
def test_the_plex_database_node_installs_beside_a_worker_node(mac, port_9494_taken, installed_port):
    if installed_port:
        _agent(mac, DATABASE_NODE, {"ProgramArguments": ["PlexDbNode", "--port", installed_port]})
    command, said = _install_database_node(mac)
    assert command[2] == "9500" if installed_port else 9494 < int(command[2]) < 9514, said


def test_the_plex_database_node_leaves_a_stopped_worker_nodes_port_alone(mac, port_9494_taken):
    _agent(mac, WORKER_NODE, {"EnvironmentVariables": {"NODE_PORT": "9495"}})
    command, said = _install_database_node(mac)
    assert 9495 < int(command[2]) < 9514, said


def _picked_port(mac: Path, installer: Path, installed_port: str = "", stubs: str = "") -> int:
    """The port an installer takes without --port: its own lines, as a full run says it only on a real Mac."""
    text = installer.read_text(encoding="utf-8")
    start = text.index('if [[ -z "$port" ]]; then')
    lines = text[start : text.index("\nfi\n", start) + len("\nfi")]
    script = f"""set -euo pipefail
source ./_common.sh
{stubs}
port=""; old_port="{installed_port}"
{lines}
echo "$port"
"""
    env = {**os.environ, "HOME": str(mac / "home"), "PATH": f"{mac / 'bin'}:{os.environ['PATH']}"}
    result = run_bash(script, env=env)
    assert result.returncode == 0, result.stderr
    return int(result.stdout)


def test_the_command_from_add_node_runs_beside_a_plex_database_node(mac, port_9494_taken):
    result = _install(mac, "--app", APP, "--code", CODE)
    assert "is in use" not in result.stderr
    assert (mac / "downloads").exists(), result.stderr


def test_the_worker_node_installs_beside_a_plex_database_node(mac, port_9494_taken):
    assert 9494 < _picked_port(mac, INSTALLER) < 9514
    assert _picked_port(mac, INSTALLER, "9500") == 9500


def test_the_worker_node_leaves_a_stopped_plex_database_nodes_port_alone(mac, port_9494_taken):
    _agent(mac, DATABASE_NODE, {"ProgramArguments": ["PlexDbNode", "--port", "9495"]})
    assert 9495 < _picked_port(mac, INSTALLER) < 9514


@pytest.mark.parametrize("script", ["install.sh", "install-worker.sh"])
def test_a_port_the_installer_picked_is_not_refused_a_moment_later(mac, script):
    # Free on the first look and busy on the next, as when another program takes it in between.
    port_busy = 'port_busy() { [[ -e "$HOME/looked" ]] || { : >"$HOME/looked"; return 1; }; }'
    assert _picked_port(mac, MACOS / script, stubs=port_busy) == 9494


def test_a_port_the_user_picked_is_never_swapped_for_another(mac, port_9494_taken):
    result = _install(mac, "--app", APP, "--code", CODE, "--port", "9494")
    assert result.returncode == 1
    assert "Port 9494 is in use" in result.stderr


@pytest.mark.parametrize(
    "url",
    [
        "192.0.2.10:8080",
        "ftp://app",
        "http://",
        "http://user:pw@app",
        "http://app/?x=1",
        "http://app#top",
        "http://a b",
    ],
)
def test_a_bad_app_address_stops_before_any_download(mac, url):
    _refused(mac, _install(mac, "--app", url, "--code", CODE), "--app must be the app's http(s) address")


@pytest.mark.parametrize("code", ["K7QF", "K7QF-29XM1", "K7QF-29X0", "K7QF-29XU", "K7QF;29XM"])
def test_a_bad_code_stops_before_any_download_without_repeating_it(mac, code):
    _refused(mac, _install(mac, "--app", APP, "--code", code), "--code isn't a code from the app")


def test_a_code_without_an_address_is_refused(mac):
    _refused(mac, _install(mac, "--code", CODE), "--code needs --app")


def test_an_address_without_a_code_is_refused_until_the_node_is_paired(mac):
    _refused(mac, _install(mac, "--app", APP), "so --app needs --code")


@pytest.mark.parametrize(
    ("version", "args", "message"),
    [
        ("5.5.1.dev2755", [], "A dev build needs --commit too"),
        ("5.5.1.dev2755", ["--commit", "0123456"], "--commit must be a full commit"),
        ("5.5.1.dev2755", ["--commit", "main"], "--commit must be a full commit"),
        ("5.5.1/../x", ["--commit", BUILD], "--version must be the app's version"),
        ("5.5.0", [], "supports app version 5.6.0 and later"),
    ],
    ids=["no-commit", "short-commit", "branch", "bad-version", "too-old"],
)
def test_a_version_it_cannot_install_stops_before_any_download(mac, version, args, message):
    _refused(mac, _install(mac, *args, version=version), message)


@pytest.mark.parametrize("version", ["5.5.1.dev2755", "5.7.0.dev3+g415a1014", "0.0.0.dev0"])
def test_a_dev_build_with_its_commit_reaches_the_download(mac, version):
    result = _install(mac, "--commit", BUILD, version=version)
    assert (mac / "downloads").exists(), result.stderr


def test_a_mistyped_option_is_named_without_its_value(mac):
    _refused(mac, _install(mac, f"--cod={CODE}"), "Unknown option --cod.")


def _paired(mac: Path) -> Path:
    config = mac / "home/Library/Application Support/MediaPreviewGenerator/WorkerNode/config"
    config.mkdir(parents=True)
    (config / "node.json").write_text(json.dumps({"id": "n", "key": "k", "app": {"url": APP, "key": "linkkey"}}))
    return config


@pytest.mark.parametrize(
    ("args", "paired"),
    [
        (["--app", f"{APP}/previews/", "--code", "k7qf29xm"], False),
        (["--app", "https://[::1]:8443", "--code", CODE, "--name", "gaming pc"], False),
        (["--app", APP], True),
        ([], False),
    ],
    ids=["path-and-typed-code", "ipv6-and-name", "paired-needs-no-code", "by-address"],
)
def test_good_options_reach_the_download(mac, args, paired):
    if paired:
        _paired(mac)
    result = _install(mac, *args)
    assert result.returncode != 0
    assert (mac / "downloads").exists(), result.stderr


def _login_item(tmp_path: Path, mac: Path, *, old: dict[str, str] | None = None, **given: str) -> dict[str, str]:
    """The login item's environment as the installer builds it, over the previous login item's ``old`` one."""
    agent = tmp_path / "agent.plist"
    if old is not None:
        agent.write_bytes(plistlib.dumps({"EnvironmentVariables": old}))
    values = {"app_url": "", "code": "", "node_name": "", **given}
    assignments = "\n".join(f'{key}="{value}"' for key, value in values.items())
    block = TEXT[TEXT.index('extra="    <key>EnvironmentVariables</key>') : TEXT.index("# Standard + Nice")]
    keep = TEXT[TEXT.index('kept_code=""\n') : TEXT.index('old_real_python="$(real_python')]
    script = f"""set -euo pipefail
source ./_common.sh
agent="{agent}"; ffmpeg_dir=/f; env_dir=/e; config_dir=/c; temp_dir=/t; port=9494; git_sha=""; model_env=()
{assignments}
{function_source(INSTALLER, "keep_link_settings")}
{keep}
{block}
printf '<plist version="1.0"><dict>\\n%s\\n</dict></dict></plist>\\n' "$extra"
"""
    env = {**os.environ, "PATH": f"{mac / 'bin'}:{os.environ['PATH']}"}
    result = run_bash(script, env=env)
    assert result.returncode == 0, result.stderr
    environment = plistlib.loads(result.stdout.encode())["EnvironmentVariables"]
    assert environment["NODE_INSTALLER"] == "macos"
    return {key: value for key, value in environment.items() if key in ("APP_URL", "NODE_CODE", "NODE_NAME")}


OLD = {"APP_URL": "http://old:8080", "NODE_CODE": "AAAA-2222", "NODE_NAME": "old & name"}


def test_the_login_item_gets_the_link_settings(tmp_path, mac):
    env = _login_item(tmp_path, mac, app_url=APP, code=CODE, node_name="a<b")
    assert env == {"APP_URL": APP, "NODE_CODE": CODE, "NODE_NAME": "a<b"}


def test_an_update_keeps_the_link_settings(tmp_path, mac):
    assert _login_item(tmp_path, mac, old=OLD) == OLD


def test_a_new_address_keeps_the_code_and_name(tmp_path, mac):
    assert _login_item(tmp_path, mac, old=OLD, app_url=APP) == {**OLD, "APP_URL": APP}


def test_a_node_added_by_address_gets_none_of_them(tmp_path, mac):
    assert _login_item(tmp_path, mac, old={"NODE_PORT": "9494"}) == {}


def _ending(
    tmp_path: Path, mac: Path, *, app_url: str = APP, health: list[dict] | None = None
) -> subprocess.CompletedProcess[str]:
    """Run the installer's last block with the node's health answering each of ``health`` in turn, then the last."""
    answers = tmp_path / "answers"
    answers.mkdir()
    for number, body in enumerate(health or [{"ok": True}]):
        (answers / str(number)).write_text(json.dumps(body))
    _stub(
        mac / "bin",
        "curl",
        f"""#!/bin/sh
echo "$@" >>"{tmp_path}/asked"
n=$(($(wc -l <"{tmp_path}/asked") - 1))
[ -f "{answers}/$n" ] || n=$(($(ls "{answers}" | wc -l) - 1))
cat "{answers}/$n"
""",
    )
    (tmp_path / "env").mkdir()
    _stub(tmp_path / "env" / "bin", "python", f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    block = TEXT[
        TEXT.index("# link_status: the node's own") : TEXT.index('if [[ "$keep_env" != true && "$env_was_there"')
    ]
    script = f"""set -euo pipefail
source ./_common.sh
env_dir="{tmp_path}/env"; log_dir=/logs; link_wait_s=2; health="http://127.0.0.1:9494/v1/health"
port=9494; old_port=""; key=localkey; label=x; app_url="{app_url}"; code="{CODE}"
{block}
"""
    env = {**os.environ, "PATH": f"{mac / 'bin'}:{os.environ['PATH']}"}
    return run_bash(script, env=env)


def _health(state: str, problem: str = "") -> dict:
    return {"ok": True, "app": {"url": APP, "state": state, "problem": problem}}


def test_a_connected_node_says_so_without_the_address_or_key_advice(tmp_path, mac):
    result = _ending(tmp_path, mac, health=[_health("connecting"), _health("connected")])
    assert result.returncode == 0, result.stderr
    assert f"Connected to {APP}\n" in result.stdout
    for unwanted in ("localkey", CODE, "Paste"):
        assert unwanted not in result.stdout + result.stderr
    asked = (tmp_path / "asked").read_text().splitlines()
    assert len(asked) == 2
    assert asked[0].endswith(" http://127.0.0.1:9494/v1/health")


def test_a_connected_node_with_a_problem_shows_it(tmp_path, mac):
    result = _ending(tmp_path, mac, health=[_health("connected", "This code isn't valid.")])
    assert result.returncode == 0, result.stderr
    assert f"Connected to {APP}\nThis code isn't valid.\n" in result.stdout


@pytest.mark.parametrize("state", ["refused", "connecting"])
def test_a_node_that_did_not_connect_shows_its_problem_and_fails(tmp_path, mac, state):
    result = _ending(tmp_path, mac, health=[_health(state, f"Can't reach {APP} (refused).")])
    assert result.returncode == 1
    assert f"The node says: Can't reach {APP} (refused).\n" in result.stderr
    assert f"didn't connect to {APP}" in result.stderr
    assert "copy a new command" in result.stderr
    assert "/logs/node.err.log" in result.stderr
    asked = len((tmp_path / "asked").read_text().splitlines())
    # A refusal is final; anything else is asked again until the time is up.
    assert asked == 1 if state == "refused" else asked > 1


def test_a_node_that_says_nothing_about_the_app_fails_without_quoting_it(tmp_path, mac):
    result = _ending(tmp_path, mac)
    assert result.returncode == 1
    assert "didn't connect" in result.stderr
    assert "The node says" not in result.stderr


def test_without_an_app_address_the_installer_ends_as_before(tmp_path, mac):
    result = _ending(tmp_path, mac, app_url="")
    assert result.returncode == 0, result.stderr
    assert "Key:     localkey" in result.stdout
    assert "Connecting to" not in result.stdout
    assert not (tmp_path / "asked").exists()


@pytest.fixture
def stand_in():
    server = StandInApp(("127.0.0.1", 0), CODE, hold_s=0)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def test_a_real_node_pairs_with_the_stand_in_app(stand_in, tmp_path, capsys):
    me = identity.load_identity(str(tmp_path), announce_key=False)
    runner = LinkRunner(stand_in, CODE, str(tmp_path), me, "http://127.0.0.1:9", ["worker"])

    runner.start()
    wait_for(lambda: runner.status()["state"] == "connected")
    runner.stop(1.0)

    said = capsys.readouterr().out.splitlines()
    assert said[:2] == [f"paired {me.name}", "next"]
    assert "bye" in said
