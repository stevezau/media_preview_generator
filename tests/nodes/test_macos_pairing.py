"""install-worker.sh with --app: what it checks before downloading, what goes into the login item, and how it ends."""

from __future__ import annotations

import hashlib
import json
import os
import plistlib
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from media_preview_generator.nodes.link import wire
from tests.nodes.macos_sh import BASH_TIMEOUT_S, MACOS, function_source, needs_bash, run_bash
from tests.nodes.stand_in_app import NODE_ID, StandInApp

INSTALLER = MACOS / "install-worker.sh"
TEXT = INSTALLER.read_text(encoding="utf-8")
CODE = "K7QF-29XM"
APP = "http://192.0.2.10:8080"

pytestmark = needs_bash

# plutil -extract <key path> raw -o - <file>, for a plist or a JSON file, failing like it for a missing key.
PLUTIL = f"""#!{sys.executable}
import json, plistlib, sys
key, path = sys.argv[2], sys.argv[-1]
try:
    data = open(path, "rb").read()
    value = json.loads(data) if data.lstrip().startswith(b"{{") else plistlib.loads(data)
    for part in key.split("."):
        value = value[part]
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
    _stub(stubs, "curl", f'#!/bin/sh\necho "$@" >>"{tmp_path}/downloads"\nexit 1\n')
    (tmp_path / "home").mkdir()
    return tmp_path


def _install(mac: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "HOME": str(mac / "home"), "PATH": f"{mac / 'bin'}:{os.environ['PATH']}"}
    return subprocess.run(
        ["bash", str(INSTALLER), "--version", "99.0.0", *args],
        capture_output=True,
        text=True,
        env=env,
        check=False,
        timeout=BASH_TIMEOUT_S,
    )


def _refused(mac: Path, result: subprocess.CompletedProcess[str], message: str) -> None:
    assert result.returncode == 1
    assert message in result.stderr
    assert "K7QF" not in result.stdout + result.stderr
    assert not (mac / "downloads").exists()
    assert not (mac / "home" / "Library").exists()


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
    keep = TEXT[TEXT.index('kept_code=""\n') : TEXT.index("# The key the node has now")]
    script = f"""set -euo pipefail
source ./_common.sh
agent="{agent}"; ffmpeg_dir=/f; env_dir=/e; config_dir=/c; temp_dir=/t; port=9494; git_sha=""; model_env=()
{assignments}
{function_source(INSTALLER, "plist_value")}
{function_source(INSTALLER, "keep_link_settings")}
{keep}
{block}
printf '<plist version="1.0"><dict>\\n%s\\n</dict></dict></plist>\\n' "$extra"
"""
    env = {**os.environ, "PATH": f"{mac / 'bin'}:{os.environ['PATH']}"}
    result = run_bash(script, env=env)
    assert result.returncode == 0, result.stderr
    environment = plistlib.loads(result.stdout.encode())["EnvironmentVariables"]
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
    tmp_path: Path,
    mac: Path,
    *,
    app_url: str = APP,
    code: str = "",
    old_key: str = "",
    link: dict | None = None,
    answers: str = '{"error": {"kind": "auth", "message": "no"}}',
    log: list[dict] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run the installer's last block with node.json holding ``link``, the app answering ``answers``."""
    config = tmp_path / "config"
    (config / "logs").mkdir(parents=True)
    node = {"id": "n", "key": "localkey", **({"app": link} if link else {})}
    (config / "node.json").write_text(json.dumps(node))
    (config / "logs" / "app.log").write_text("".join(json.dumps(line) + "\nnot json\n" for line in log or []))
    _stub(mac / "bin", "curl", f"#!/bin/sh\nprintf '%s' '{answers}'\n")
    block = TEXT[TEXT.index("# link_paired: node.json") : TEXT.index('if [[ "$keep_env" != true && "$env_was_there"')]
    script = f"""set -euo pipefail
source ./_common.sh
config_dir="{config}"; env_dir="{tmp_path}/env"; log_dir=/logs; link_wait_s=1
started_at="2030-01-01 00:00:00"; port=9494; old_port=""; key=localkey; label=x
app_url="{app_url}"; code="{code}"; kept_code=""; old_link_key="{old_key}"
{function_source(INSTALLER, "plist_value")}
{block}
"""
    (tmp_path / "env").mkdir()
    _stub(tmp_path / "env" / "bin", "python", f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    env = {**os.environ, "PATH": f"{mac / 'bin'}:{os.environ['PATH']}"}
    return run_bash(script, env=env)


def _link(code: str = CODE, key: str = "linkkey") -> dict:
    return {"url": APP, "key": key, "node_id": "x", "code_hash": hashlib.sha256(code.encode()).hexdigest()}


def test_a_connected_node_says_so_without_the_address_or_key_advice(tmp_path, mac):
    result = _ending(tmp_path, mac, code=CODE, link=_link())
    assert result.returncode == 0, result.stderr
    assert f"Connected to {APP}\n" in result.stdout
    for secret in ("localkey", "linkkey", CODE, "Paste"):
        assert secret not in result.stdout + result.stderr


@pytest.mark.parametrize("hashed", ["k7qf29xm", "K7QF29XM", "K7QF-29XM"])
def test_the_same_command_again_counts_as_connected(tmp_path, mac, hashed):
    result = _ending(tmp_path, mac, code="k7qf29xm", old_key="linkkey", link=_link(hashed))
    assert result.returncode == 0, result.stderr


def test_a_new_code_that_gave_a_new_key_counts_as_connected(tmp_path, mac):
    result = _ending(tmp_path, mac, code=CODE, old_key="oldkey", link=_link("other", key="newkey"))
    assert result.returncode == 0, result.stderr


def _line(message: str, *, level: str = "ERROR", mod: str = "link", ts: str = "2030-01-01 00:00:05.000") -> dict:
    return {"ts": ts, "level": level, "msg": message, "mod": mod}


@pytest.mark.parametrize(
    ("code", "old_key", "link", "answers"),
    [
        (CODE, "", None, '{"error": {"kind": "auth"}}'),
        (CODE, "linkkey", _link("AAAA-2222"), '{"error": {"kind": "auth"}}'),
        ("", "linkkey", _link(), "<html>Sign in</html>"),
    ],
    ids=["never-paired", "new-code-refused", "new-address-is-not-the-app"],
)
def test_a_node_that_did_not_connect_shows_its_own_error_and_fails(tmp_path, mac, code, old_key, link, answers):
    log = [
        _line("an old one", ts="2029-12-31 23:59:59.000"),
        _line(f"This code no longer works ({CODE}).", level="WARNING"),
        _line("a GPU warning", level="WARNING", mod="info"),
        _line("just news", level="INFO"),
    ]
    result = _ending(tmp_path, mac, code=code, old_key=old_key, link=link, answers=answers, log=log)
    assert result.returncode == 1
    assert "Connected to" not in result.stdout.replace("Connecting to", "")
    shown = "XXXX-XXXX" if code else CODE
    assert f"The node says: This code no longer works ({shown})." in result.stderr
    assert f"didn't connect to {APP}" in result.stderr
    assert "/logs/node.err.log" in result.stderr


def test_an_error_from_elsewhere_is_shown_when_the_link_logged_none(tmp_path, mac):
    result = _ending(tmp_path, mac, log=[_line("The node didn't start: no FFmpeg", mod="wsgi")])
    assert "The node says: The node didn't start: no FFmpeg" in result.stderr


def test_without_an_app_address_the_installer_ends_as_before(tmp_path, mac):
    result = _ending(tmp_path, mac, app_url="")
    assert result.returncode == 0, result.stderr
    assert "Key:     localkey" in result.stdout
    assert "Connect" not in result.stdout


@pytest.fixture
def stand_in():
    server = StandInApp(("127.0.0.1", 0), CODE, hold_s=0)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    yield server, f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def _post(url: str, body: dict, headers: dict[str, str] | None = None) -> tuple[int, dict]:
    request = urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=5) as answer:
            return answer.status, json.load(answer)
    except urllib.error.HTTPError as error:
        return error.code, json.load(error)


def test_the_stand_in_app_speaks_the_contract(stand_in):
    server, url = stand_in
    assert _post(url + wire.ROUTE_PAIR, {"code": "AAAA-2222"})[0] == 403
    status, paired = _post(url + wire.ROUTE_PAIR, {"code": "k7qf29xm", "name": "ci"})
    assert (status, paired) == (200, {"node_id": NODE_ID, "key": server.key, "name": "ci"})
    assert _post(url + wire.ROUTE_NEXT, {})[0] == 401
    auth = {"Authorization": f"Bearer {paired['key']}", wire.NODE_HEADER: NODE_ID}
    assert _post(url + wire.ROUTE_NEXT, {}, auth) == (200, {"messages": []})
    assert _post(f"{url}{wire.ROUTE_ANSWER}/m1", {}, auth) == (200, {})
    assert _post(url + wire.ROUTE_BYE, {}, auth) == (200, {})


def test_the_installers_probe_recognises_the_stand_in(stand_in):
    _, url = stand_in
    result = run_bash(f'app_url="{url}"\n{function_source(INSTALLER, "app_answers")}\napp_answers')
    assert result.returncode == 0
