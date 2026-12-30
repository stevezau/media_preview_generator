"""A Mac node updating itself: what it asks GitHub, what it downloads and runs, and what it says afterwards.

GitHub is a real HTTP server on 127.0.0.1 and the installer it serves is a real bash script that records how it was
run.
"""

from __future__ import annotations

import json
import os
import re
import socket
import stat
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socketserver import TCPServer

import pytest

from media_preview_generator import __file__ as package_file
from media_preview_generator.nodes.server import self_update
from tests.helpers.waiting import wait_for
from tests.nodes.macos_sh import needs_bash
from tests.nodes.node_http import direct_session

pytestmark = needs_bash

COMMIT = "0123456789abcdef" * 2 + "01234567"
VERSION = "5.8.2.dev48+gabc.d20261230"
OLD_VERSION = "5.8.1"
OLD_COMMIT = "f" * 40
FILES = ("_common.sh", "install-worker.sh", "worker-env.lock", "a-later-installers.file")

# Records its environment and arguments, then does what the files in HOME tell it to. The arguments come last: the tests
# wait for them, and then read the rest.
INSTALLER = """#!/bin/bash
env > "$HOME/env.txt"
echo "installer says hello"
printf '%s\\n' "$@" > "$HOME/args.txt"
while [[ -f "$HOME/hold" ]]; do sleep 0.05; done
[[ ! -f "$HOME/fail" ]] || { cp "$HOME/fail" "$MPG_FAILURE_FILE"; exit 1; }
[[ ! -f "$HOME/die" ]] || exit 3
"""


class GitHub(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.compare: dict[str, tuple[int, str]] = {"main": (200, "ahead"), "dev": (200, "ahead")}
        self.files: dict[str, tuple[int, bytes]] = {name: (200, f"# {name}\n".encode()) for name in FILES}
        self.files["install-worker.sh"] = (200, INSTALLER.encode())
        self.folder: tuple[int, object] = (
            200,
            [*({"name": name, "type": "file"} for name in FILES), {"name": "icon", "type": "dir"}],
        )
        self.asked: list[str] = []

    def server_bind(self) -> None:
        TCPServer.server_bind(self)
        self.server_name, self.server_port = "127.0.0.1", self.server_address[1]

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_port}"


class _Handler(BaseHTTPRequestHandler):
    server: GitHub

    def log_message(self, format: str, *args: object) -> None:
        pass

    def _send(self, status: int, body: bytes, headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        path, _, query = self.path.partition("?")
        self.server.asked.append(self.path)
        if path.startswith("/api/compare/"):
            branch = path.rsplit("...", 1)[1]
            status, verdict = self.server.compare[branch]
            self._send(status, json.dumps({"status": verdict}).encode())
            return
        if path == "/api/contents/nodes/macos":
            status, listing = self.server.folder
            self._send(status, json.dumps(listing).encode())
            return
        name = path.rsplit("/", 1)[1]
        status, body = self.server.files.get(name, (404, b""))
        self._send(status, body, {"Location": "http://elsewhere.invalid/x"} if status == 302 else None)


@pytest.fixture
def github():
    server = GitHub()
    thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    yield home
    # Lets a held installer end.
    (home / "hold").unlink(missing_ok=True)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def make(tmp_path, github, home):
    folder = tmp_path / "config" / "update"
    over = threading.Event()

    def build(running=lambda: 0, version=OLD_VERSION, commit=OLD_COMMIT, **kwargs) -> self_update.SelfUpdate:
        kwargs.setdefault("api_url", f"{github.url}/api")
        kwargs.setdefault("raw_url", f"{github.url}/raw")
        kwargs.setdefault("session", direct_session())
        kwargs.setdefault("poll_s", 0.01)
        return self_update.SelfUpdate(str(folder), lambda: 0 if over.is_set() else running(), version, commit, **kwargs)

    build.folder = folder
    yield build
    # An update still waiting would go on sleeping in the tests after this one: it goes on, and finds no such commit.
    github.compare = dict.fromkeys(github.compare, (404, ""))
    over.set()
    for thread in threading.enumerate():
        if thread.name == "node-update":
            thread.join(10)
            assert not thread.is_alive()


def _state(update: self_update.SelfUpdate, state: str) -> dict:
    def reached() -> dict | None:
        block = update.block()
        return block if block["state"] == state else None

    return wait_for(reached, what=f"the update to be {state!r}")


def _idle() -> dict:
    return {"state": "", "version": "", "message": ""}


def _stored(folder: Path) -> dict:
    return json.loads((folder / "update.json").read_text())


def _installed(make, home) -> self_update.SelfUpdate:
    """An update whose installer is running and held."""
    (home / "hold").write_text("")
    update = make()
    update.start(VERSION, COMMIT)
    wait_for(lambda: (home / "args.txt").exists() and (home / "args.txt").read_text().endswith("\n"))
    _state(update, "installing")
    return update


def _installer_ends(home: Path, update: self_update.SelfUpdate) -> dict:
    (home / "hold").unlink()
    return _state(update, "failed")


def test_nothing_asked(make):
    assert make().block() == _idle()
    assert not make.folder.exists()


@pytest.mark.parametrize(
    "commit", [COMMIT.upper(), COMMIT[:39], COMMIT + "0", COMMIT + "\n", "main", "", "../" + COMMIT[3:], None, 5]
)
def test_a_commit_that_isnt_40_lowercase_hex_is_refused(make, github, commit):
    update = make()
    with pytest.raises(ValueError, match="commit"):
        update.start(VERSION, commit)
    assert update.block() == _idle() and not github.asked


@pytest.mark.parametrize(
    "version",
    ["5.8", "v5.8.2", "5.8.2\n", "5.8.2 --port 1", "5.8.2.dev", "5.8.2+", "-5.8.2", "5.8.2;x", "", None, 582],
)
def test_a_version_the_installer_wouldnt_take_is_refused(make, github, version):
    update = make()
    with pytest.raises(ValueError, match="version"):
        update.start(version, COMMIT)
    assert update.block() == _idle() and not github.asked


@pytest.mark.parametrize(
    ("main", "dev", "asked"),
    [
        ((200, "ahead"), (404, ""), ["main"]),
        ((200, "identical"), (404, ""), ["main"]),
        ((200, "diverged"), (200, "ahead"), ["main", "dev"]),
        ((404, ""), (200, "identical"), ["main", "dev"]),
    ],
)
def test_a_commit_on_main_or_dev_is_installed(make, github, home, main, dev, asked):
    github.compare = {"main": main, "dev": dev}
    _installed(make, home)

    compares = [f"/api/compare/{COMMIT}...{branch}?per_page=1&page=2" for branch in asked]
    downloads = [f"/raw/{COMMIT}/nodes/macos/{name}" for name in FILES]
    assert github.asked == [*compares, f"/api/contents/nodes/macos?ref={COMMIT}", *downloads]


def test_every_file_beside_the_installer_is_there_for_it(make, github, home):
    _installed(make, home)
    installer = make.folder / "installer"
    assert {path.name: path.read_bytes() for path in installer.iterdir()} == {
        name: body for name, (_status, body) in github.files.items()
    }


@pytest.mark.parametrize("name", ["../node.json", "a/b", "..", ".", "", "/etc/passwd"])
def test_a_name_that_isnt_a_plain_file_name_is_left_out(make, github, home, name):
    github.folder[1].append({"name": name, "type": "file"})
    _installed(make, home)
    assert {path.name for path in (make.folder / "installer").iterdir()} == set(FILES)


def test_what_the_installer_reads_beside_it_is_directly_in_its_folder():
    """Only the folder's own files are downloaded, and a node that is already installed can't learn to fetch more."""
    folder = Path(__file__).parents[2] / self_update.INSTALLER_FOLDER
    scripts = (folder / name for name in (self_update.INSTALLER, "_common.sh"))
    read = {found for script in scripts for found in re.findall(r"\$\{?here\}?/([^\s\"';)]+)", script.read_text())}
    assert read >= {"_common.sh", "worker-env.lock", "micromamba.pins"}
    assert [name for name in read if "/" in name or not (folder / name).is_file()] == []
    # The command the app shows for a Mac names the files it downloads.
    script = (Path(package_file).parent / "web/static/js/node_command.js").read_text(encoding="utf-8")
    pasted = re.search(r"const MAC_FILES = '\{(.*?)\}';", script)
    assert read <= set(pasted.group(1).split(","))


def test_every_file_of_the_installers_folder_has_a_name_it_downloads():
    folder = Path(__file__).parents[2] / self_update.INSTALLER_FOLDER
    names = [path.name for path in folder.iterdir() if path.is_file()]
    assert self_update.INSTALLER in names
    assert [name for name in [*names, ".gitignore"] if not self_update._FILE_NAME.fullmatch(name)] == []


@pytest.mark.parametrize(
    "folder",
    [
        (404, {"message": "Not Found"}),
        (200, {"message": "a file, not a folder"}),
        (200, ["install-worker.sh"]),
        (200, [{"name": "_common.sh", "type": "file"}]),
        (200, [{"name": 5, "type": "file"}]),
    ],
    ids=["missing", "not-a-list", "not-entries", "no-installer", "not-a-name"],
)
def test_a_folder_list_that_cant_be_used_runs_nothing(make, github, home, folder):
    github.folder = folder
    update = make()
    update.start(VERSION, COMMIT)

    assert _state(update, "failed")["message"].startswith("Couldn't download the installer: ")
    assert not [path for path in github.asked if path.startswith("/raw/")]
    assert not (home / "args.txt").exists()


@pytest.mark.parametrize(
    ("main", "dev"),
    [
        ((200, "diverged"), (200, "behind")),
        ((200, "behind"), (200, "diverged")),
        ((404, ""), (404, "")),
        ((200, "something new"), (404, "")),
    ],
)
def test_a_commit_on_neither_branch_is_not_installed(make, github, home, main, dev):
    github.compare = {"main": main, "dev": dev}
    update = make()
    update.start(VERSION, COMMIT)

    block = _state(update, "failed")

    assert block["version"] == VERSION and COMMIT[:7] in block["message"] and "main or dev" in block["message"]
    assert not [path for path in github.asked if path.startswith("/raw/")]
    assert not (home / "args.txt").exists()


@pytest.mark.parametrize("status", [403, 429, 500, 302])
def test_github_not_answering_the_question_fails_the_update(make, github, home, status):
    github.compare = {"main": (status, "ahead"), "dev": (200, "ahead")}
    update = make()
    update.start(VERSION, COMMIT)

    block = _state(update, "failed")

    assert f"HTTP {status}" in block["message"]
    assert not [path for path in github.asked if path.startswith("/raw/")]
    assert not (home / "args.txt").exists()


def test_github_offline_fails_the_update(make, home):
    with socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))
        port = closed.getsockname()[1]
    update = make(api_url=f"http://127.0.0.1:{port}")
    update.start(VERSION, COMMIT)

    assert "couldn't reach GitHub" in _state(update, "failed")["message"]
    assert not (home / "args.txt").exists()


@pytest.mark.parametrize("answer", [(404, b""), (500, b""), (302, b""), (200, b"x" * (2 * 1024 * 1024 + 1))])
def test_a_download_that_goes_wrong_runs_nothing(make, github, home, answer):
    github.files["worker-env.lock"] = answer
    update = make()
    update.start(VERSION, COMMIT)

    block = _state(update, "failed")

    assert block["message"].startswith("Couldn't download the installer: ")
    if len(answer[1]) > self_update.MAX_DOWNLOAD_BYTES:
        assert block["message"] == "Couldn't download the installer: a file is too large."
    assert not (home / "args.txt").exists()


def test_the_installer_is_run_with_the_target_and_without_an_icon(make, home):
    _installed(make, home)
    assert (home / "args.txt").read_text().splitlines() == ["--version", VERSION, "--commit", COMMIT, "--no-icon"]
    assert (make.folder / "install.log").read_text() == "installer says hello\n"


def test_a_node_with_the_menu_bar_icon_keeps_it(make, home):
    (home / "Applications" / "Media Preview Node.app").mkdir(parents=True)
    _installed(make, home)
    assert "--no-icon" not in (home / "args.txt").read_text().splitlines()


def test_the_installer_gets_an_environment_without_the_nodes_secrets(make, home, monkeypatch):
    for name, value in {
        "NODE_KEY": "secret-key",
        "NODE_CODE": "K7QF-29XM",
        "APP_URL": "http://app:8080",
        "CONFIG_DIR": "/c",
        "GITHUB_TOKEN": "ghp_secret",
        "MPG_WORKER_TEST_ICON": "/tmp/icon.zip",
        "USER": "tester",
        "LOGNAME": "tester",
        "TMPDIR": "/tmp",
        "LANG": "C",
    }.items():
        monkeypatch.setenv(name, value)

    _installed(make, home)

    env = dict(line.split("=", 1) for line in (home / "env.txt").read_text().splitlines())
    # bash sets these itself.
    for name in ("PWD", "SHLVL", "_", "OLDPWD"):
        env.pop(name, None)
    assert env == {
        "HOME": str(home),
        "USER": "tester",
        "LOGNAME": "tester",
        "TMPDIR": "/tmp",
        "LANG": "C",
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "MPG_FAILURE_FILE": str(make.folder / "failure"),
        "MPG_WORKER_TEST_ICON": "/tmp/icon.zip",
    }


def test_the_installer_runs_in_a_session_of_its_own(make, home):
    update = _installed(make, home)
    pid = _stored(make.folder)["pid"]
    assert os.getsid(pid) == pid != os.getsid(0)
    assert update.block()["state"] == "installing"


def test_the_update_folder_is_private(make, home):
    _installed(make, home)
    assert stat.S_IMODE(make.folder.stat().st_mode) == 0o700


def test_it_waits_for_the_files_running_here(make, github, home):
    busy, counted = [1], []
    (home / "hold").write_text("")

    def running() -> int:
        counted.append(busy[0])
        return busy[0]

    update = make(running=running)
    update.start(VERSION, COMMIT)

    wait_for(lambda: len(counted) >= 3)
    assert update.block() == {"state": "waiting", "version": VERSION, "message": ""}
    assert not github.asked
    busy[0] = 0
    _state(update, "installing")


def test_it_gives_up_waiting_after_30_minutes(make, github):
    clock = Clock()
    update = make(running=lambda: 1, clock=clock)
    update.start(VERSION, COMMIT)
    _state(update, "waiting")

    clock.now += 30 * 60 - 1
    assert update.block()["state"] == "waiting"
    clock.now += 2

    assert "30 minutes" in _state(update, "failed")["message"]
    assert not github.asked


def test_a_second_update_is_refused_while_one_runs(make, home):
    update = _installed(make, home)
    with pytest.raises(self_update.UpdateRunning):
        update.start(VERSION, COMMIT)


def test_a_second_update_is_refused_while_waiting(make):
    update = make(running=lambda: 1)
    update.start(VERSION, COMMIT)
    with pytest.raises(self_update.UpdateRunning):
        update.start(VERSION, COMMIT)


def test_an_unexpected_error_is_said_without_its_class(make, loguru_caplog):
    def broken() -> int:
        raise RuntimeError("boom")

    update = make(running=broken)
    update.start(VERSION, COMMIT)

    assert _state(update, "failed")["message"] == (
        "An unexpected error stopped the update. The node's log has the details."
    )
    assert "boom" in loguru_caplog.text


def test_a_failed_update_says_why_and_can_be_tried_again(make, home, loguru_caplog):
    (home / "fail").write_text("Couldn't set up Python.\nsecond line\n")
    update = _installed(make, home)

    assert _installer_ends(home, update) == {
        "state": "failed",
        "version": VERSION,
        "message": "Couldn't set up Python.",
    }
    assert _stored(make.folder)["state"] == "failed"
    update.block()
    assert loguru_caplog.text.count("Couldn't set up Python.") == 1
    assert f"Updating this node from {OLD_VERSION} to {VERSION}" in loguru_caplog.text

    (home / "fail").unlink()
    (home / "hold").write_text("")
    update.start(VERSION, COMMIT)
    _state(update, "installing")
    assert not (make.folder / "failure").exists()


def test_an_installer_that_says_nothing_points_at_its_log(make, home):
    (home / "die").write_text("")
    update = _installed(make, home)

    block = _installer_ends(home, update)

    assert block["message"] == f"The installer stopped. Its log is {make.folder / 'install.log'}."


def test_after_a_restart_on_the_new_version_nothing_is_asked(make, home, loguru_caplog):
    _installed(make, home)

    new = make(version=VERSION, commit=COMMIT)

    assert new.block() == _idle()
    # The installer can still fail and put the old node back, which then needs the record.
    assert _stored(make.folder)["state"] == "installing"
    assert (make.folder / "installer" / "install-worker.sh").is_file()
    assert f"Updated this node to {VERSION}" in loguru_caplog.text


def test_an_installer_that_fails_after_the_new_version_started_is_still_said_by_the_old_one(make, home):
    (home / "fail").write_text("The new node didn't answer.\n")
    _installed(make, home)
    new = make(version=VERSION, commit=COMMIT)
    assert new.block() == _idle()

    _end_installer(make, home)

    assert new.block() == _idle()
    old = make()
    assert old.block() == {"state": "failed", "version": VERSION, "message": "The new node didn't answer."}


def test_the_record_goes_once_the_installer_ends_cleanly_and_a_later_update_can_start(make, home):
    _installed(make, home)
    new = make(version=VERSION, commit=COMMIT)
    assert new.block() == _idle()

    _end_installer(make, home)

    assert new.block() == _idle()
    assert not (make.folder / "update.json").exists()
    (home / "hold").write_text("")
    new.start("5.8.3", "a" * 40)
    _state(new, "installing")
    assert _stored(make.folder)["version"] == "5.8.3"


def test_the_new_version_takes_another_update_while_the_last_installer_still_runs(make, home):
    _installed(make, home)
    new = make(version=VERSION, commit=COMMIT, running=lambda: 1)

    new.start("5.8.3", "a" * 40)

    assert new.block() == {"state": "waiting", "version": "5.8.3", "message": ""}


@pytest.mark.parametrize(("version", "commit"), [(VERSION, OLD_COMMIT), (OLD_VERSION, COMMIT)])
def test_half_a_match_isnt_the_new_version(make, home, version, commit):
    _installed(make, home)
    assert make(version=version, commit=commit).block()["state"] == "installing"


def test_a_restart_while_the_installer_runs_reads_as_installing_until_it_stops(make, home):
    (home / "fail").write_text("Port 9494 is in use.\n")
    _installed(make, home)

    # The restored old node: the installer is still running, and isn't its child.
    old = make()
    assert old.block() == {"state": "installing", "version": VERSION, "message": ""}
    with pytest.raises(self_update.UpdateRunning):
        old.start(VERSION, COMMIT)

    pid = _stored(make.folder)["pid"]
    (home / "hold").unlink()
    wait_for(lambda: (make.folder / "failure").exists())
    wait_for(lambda: not _alive(pid))
    assert _state(old, "failed")["message"] == "Port 9494 is in use."


def _alive(pid: int) -> bool:
    out = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False)
    return bool(out.stdout.strip()) and not out.stdout.strip().startswith("Z")


def _end_installer(make, home: Path) -> None:
    pid = _stored(make.folder)["pid"]
    (home / "hold").unlink()
    wait_for(lambda: not _alive(pid))


def _write(folder: Path, **fields: object) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    record = {"version": VERSION, "commit": COMMIT, "message": "", "pid": None, **fields}
    (folder / "update.json").write_text(json.dumps(record))


def test_another_process_with_the_installers_pid_isnt_the_installer(make):
    other = subprocess.Popen(["sleep", "30"])
    try:
        _write(make.folder, state="installing", pid=other.pid)
        assert make().block()["state"] == "failed"
    finally:
        other.kill()
        other.wait()


@pytest.mark.parametrize("state", ["waiting", "downloading"])
def test_a_restart_before_the_installer_ran_fails_the_update(make, state):
    _write(make.folder, state=state)
    block = make().block()
    assert block["state"] == "failed" and "restarted" in block["message"]


def test_a_stored_failure_is_still_said_after_a_restart(make):
    _write(make.folder, state="failed", message="No disk space.")
    assert make().block() == {"state": "failed", "version": VERSION, "message": "No disk space."}


@pytest.mark.parametrize("content", ["not json", "[]", '{"state": "installing"}', '{"state": "odd", "version": "1"}'])
def test_an_unreadable_record_reads_as_nothing_asked(make, content):
    make.folder.mkdir(parents=True)
    (make.folder / "update.json").write_text(content)
    assert make().block() == _idle()
