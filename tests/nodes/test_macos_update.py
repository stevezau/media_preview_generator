"""install-worker.sh keeps the running node safe while it updates: rollback leftovers, the GitHub lookup, the
firewall."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from tests.nodes.macos_sh import BASH_TIMEOUT_S, MACOS, function_source, needs_bash, run_bash

INSTALLER = MACOS / "install-worker.sh"
TEXT = INSTALLER.read_text(encoding="utf-8")
# The assignments finish reads, as the installer makes them before its recovery block.
INSTALLER_EARLY_INIT = TEXT[TEXT.index('src_dir=""\n') : TEXT.index("# Set before the recovery")]

pytestmark = needs_bash


def _settle(tmp_path: Path, *, marker: bool, previous_env: bool, previous_site: bool, copying: bool = False):
    env = tmp_path / "env"
    site = env / "lib" / "python3.12" / "site-packages"
    site.mkdir(parents=True)
    (site / "app.txt").write_text("current")
    if previous_env:
        (tmp_path / "env.previous").mkdir()
        (tmp_path / "env.previous" / "old.txt").write_text("old env")
    if previous_site:
        (site.parent / "site-packages.previous").mkdir()
        (site.parent / "site-packages.previous" / "app.txt").write_text("previous")
    if copying:
        (site.parent / "site-packages.copying").mkdir()
    if marker:
        (tmp_path / "update-in-progress").write_text("")
    result = run_bash(
        f'source ./_common.sh\nsettle_update_leftovers "{env}" "{tmp_path / "env.previous"}" '
        f'"{tmp_path / "update-in-progress"}"'
    )
    assert result.returncode == 0, result.stderr
    return env, site


def test_settle_marker_restores_the_previous_environment(tmp_path):
    env, _ = _settle(tmp_path, marker=True, previous_env=True, previous_site=False)
    assert (env / "old.txt").read_text() == "old env"
    assert not (tmp_path / "env.previous").exists()
    assert not (tmp_path / "update-in-progress").exists()


def test_settle_marker_restores_the_previous_site_packages(tmp_path):
    env, site = _settle(tmp_path, marker=True, previous_env=False, previous_site=True, copying=True)
    assert (site / "app.txt").read_text() == "previous"
    assert not (site.parent / "site-packages.previous").exists()
    assert not (site.parent / "site-packages.copying").exists()
    assert not (tmp_path / "update-in-progress").exists()


def test_settle_without_a_marker_deletes_the_leftovers(tmp_path):
    env, site = _settle(tmp_path, marker=False, previous_env=True, previous_site=True, copying=True)
    assert (site / "app.txt").read_text() == "current"
    assert not (tmp_path / "env.previous").exists()
    assert not (site.parent / "site-packages.previous").exists()
    assert not (site.parent / "site-packages.copying").exists()


def test_settle_with_nothing_to_do(tmp_path):
    env, site = _settle(tmp_path, marker=False, previous_env=False, previous_site=False)
    assert (site / "app.txt").read_text() == "current"


@pytest.fixture
def github(tmp_path):
    """A curl stub: answers by the last path part of the URL from files in stubs/, and logs argv and stdin."""
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    curl = bin_dir / "curl"
    curl.write_text(
        f"""#!/bin/bash
out=""; config=0; url="${{@: -1}}"
while [[ $# -gt 0 ]]; do
    case "$1" in
        -o) out="$2"; shift 2 ;;
        --config) config=1; shift 2 ;;
        *) shift ;;
    esac
done
printf '%s\\n' "$url" >>"{tmp_path}/argv"
if [[ $config == 1 ]]; then cat >"{tmp_path}/stdin"; fi
name="${{url##*/}}"
status=404
[[ ! -f "{stubs}/$name.status" ]] || status="$(cat "{stubs}/$name.status")"
[[ ! -f "{stubs}/$name.json" ]] || cp "{stubs}/$name.json" "$out"
printf '%s' "$status"
[[ "$status" -lt 400 ]]
""",
        encoding="utf-8",
    )
    curl.chmod(curl.stat().st_mode | stat.S_IEXEC)
    return tmp_path


def _answer(root: Path, name: str, status: int, body: dict | None = None) -> None:
    (root / "stubs" / f"{name}.status").write_text(str(status))
    if body is not None:
        (root / "stubs" / f"{name}.json").write_text(json.dumps(body))


def _on_github(root: Path, last_lines: str, token: str = "", commit: str = "") -> object:
    script = f"""set -euo pipefail
fail() {{ echo "$*" >&2; exit 1; }}
repo=example/app
archive_url=https://github.com/example/app/archive
version=5.4.0
commit="{commit}"
py="{sys.executable}"
{function_source(INSTALLER, "download")}
{function_source(INSTALLER, "json_object")}
{function_source(INSTALLER, "api_get")}
{function_source(INSTALLER, "tag_commit")}
{function_source(INSTALLER, "find_source")}
{last_lines}
"""
    env = {**os.environ, "PATH": f"{root / 'bin'}:{os.environ['PATH']}", "GITHUB_TOKEN": token}
    return run_bash(script, env=env)


def _tag_commit(root: Path, token: str = "") -> object:
    return _on_github(root, 'sha="$(tag_commit)" && echo "$sha"', token)


def _find_source(root: Path, commit: str = "") -> object:
    return _on_github(root, 'find_source; echo "$git_sha $source_url"', commit=commit)


COMMIT = "a" * 40


def test_tag_commit_404_is_not_found(github):
    _answer(github, "5.4.0", 404)
    result = _tag_commit(github)
    assert result.returncode == 2
    assert result.stdout == ""


def test_tag_commit_returns_a_lightweight_tags_commit(github):
    _answer(github, "5.4.0", 200, {"object": {"type": "commit", "sha": COMMIT}})
    result = _tag_commit(github)
    assert result.returncode == 0, result.stderr
    assert result.stdout == COMMIT + "\n"


def test_tag_commit_follows_an_annotated_tag(github):
    tag_sha = "b" * 40
    _answer(github, "5.4.0", 200, {"object": {"type": "tag", "sha": tag_sha}})
    _answer(github, tag_sha, 200, {"object": {"type": "commit", "sha": COMMIT}})
    result = _tag_commit(github)
    assert result.stdout == COMMIT + "\n"


def test_tag_commit_500_fails_without_saying_not_found(github):
    _answer(github, "5.4.0", 500)
    result = _tag_commit(github)
    assert result.returncode == 1


ARCHIVE = "https://github.com/example/app/archive"


def test_a_release_is_downloaded_by_its_tags_commit(github):
    _answer(github, "5.4.0", 200, {"object": {"type": "commit", "sha": COMMIT}})
    assert _find_source(github).stdout == f"{COMMIT} {ARCHIVE}/{COMMIT}.tar.gz\n"


def test_a_dev_build_is_downloaded_by_its_own_commit_and_looks_no_tag_up(github):
    _answer(github, "5.4.0", 200, {"object": {"type": "commit", "sha": COMMIT}})  # what a lookup would have found
    commit = "c" * 40
    result = _find_source(github, commit)
    assert (result.returncode, result.stdout) == (0, f"{commit} {ARCHIVE}/{commit}.tar.gz\n")
    assert not (github / "argv").exists()


def test_a_version_github_does_not_have_stops_the_install(github):
    _answer(github, "5.4.0", 404)
    result = _find_source(github)
    assert result.returncode == 1
    assert result.stderr == "Couldn't find version 5.4.0. Check that it is the app's version.\n"


def test_a_failed_lookup_falls_back_to_the_tag(github):
    _answer(github, "5.4.0", 500)
    result = _find_source(github)
    assert result.stdout == f" {ARCHIVE}/refs/tags/5.4.0.tar.gz\n"
    assert "can't tell when this node needs an update" in result.stderr


def test_github_token_never_on_argv(github):
    _answer(github, "5.4.0", 200, {"object": {"type": "commit", "sha": COMMIT}})
    result = _tag_commit(github, token="ghp_secret123")
    assert result.stdout == COMMIT + "\n"
    assert "ghp_secret123" not in (github / "argv").read_text()
    assert "Authorization: Bearer ghp_secret123" in (github / "stdin").read_text()


def test_a_token_with_a_quote_is_ignored(github):
    _answer(github, "5.4.0", 200, {"object": {"type": "commit", "sha": COMMIT}})
    result = _tag_commit(github, token='bad"token')
    assert result.stdout == COMMIT + "\n"
    assert not (github / "stdin").exists()


def _finish(tmp_path: Path, *, listed: str = "", **state: str) -> tuple[object, list[str]]:
    """Run finish() with launchctl and the firewall (which would call sudo) stubbed; returns the result and the calls.
    ``listed`` is the one program the firewall lists."""
    install = tmp_path / "install"
    install.mkdir(exist_ok=True)
    values = {
        "done_ok": "false",
        "stopped": "false",
        "recovery_stopped": "false",
        "app_replaced": "false",
        "env_created": "false",
        "env_moved": "false",
        "firewall_added": "false",
        "listed_before": "false",
        "src_dir": "",
        "rollback_failed": "false",
        "site_packages": "",
        "old_real_python": "",
        "new_real_python": "",
        "label": "test.label",
        "agent": str(install / "agent.plist"),
        "marker": str(install / "update-in-progress"),
        "previous_agent": str(install / "agent.previous"),
        "env_dir": str(install / "env"),
        "previous_env": str(install / "env.previous"),
        **state,
    }
    assignments = "\n".join(f'{key}="{value}"' for key, value in values.items())
    script = f"""source ./_common.sh
{assignments}
launchctl() {{ echo "launchctl $*" >>"{tmp_path}/calls"; }}
bootout_agent() {{ echo "bootout $1" >>"{tmp_path}/calls"; }}
firewall_lists() {{ [[ "$1" == "{listed}" ]]; }}
firewall_remove() {{ echo "firewall_remove $1" >>"{tmp_path}/calls"; }}
allow_through_firewall() {{ echo "allow_through_firewall $1" >>"{tmp_path}/calls"; }}
{function_source(INSTALLER, "finish")}
finish
"""
    result = run_bash(script)
    calls = (tmp_path / "calls").read_text().splitlines() if (tmp_path / "calls").exists() else []
    return result, calls


def test_finish_starts_the_restored_node_when_recovery_stopped_it(tmp_path):
    result, calls = _finish(tmp_path, recovery_stopped="true", stopped="false")
    assert result.returncode == 0
    assert calls == [f"launchctl bootstrap gui/{os.getuid()} {tmp_path / 'install' / 'agent.plist'}"]


def test_finish_run_early_restarts_the_node_and_touches_nothing_else(tmp_path):
    """Only the variables set before the recovery block hold values; finish must not trip set -u on the rest."""
    install = tmp_path / "install"
    install.mkdir()
    script = f"""set -euo pipefail
source ./_common.sh
label="test.label"; agent="{install}/agent.plist"; marker="{install}/update-in-progress"
previous_agent="{install}/agent.previous"; env_dir="{install}/env"; previous_env="{install}/env.previous"
launchctl() {{ echo "launchctl $*" >>"{tmp_path}/calls"; }}
bootout_agent() {{ echo "bootout $1" >>"{tmp_path}/calls"; }}
{INSTALLER_EARLY_INIT}
{function_source(INSTALLER, "finish")}
trap finish EXIT
recovery_stopped=true
false
"""
    result = run_bash(script)
    assert result.returncode == 1
    assert "unbound" not in result.stderr
    calls = (tmp_path / "calls").read_text().splitlines()
    assert calls == [f"launchctl bootstrap gui/{os.getuid()} {install / 'agent.plist'}"]


def test_finish_puts_the_environment_back_only_when_the_copy_exists(tmp_path):
    install = tmp_path / "install"
    (install / "env.previous").mkdir(parents=True)
    (install / "env.previous" / "old.txt").write_text("old")
    _finish(tmp_path, stopped="true", env_moved="true")
    assert (install / "env" / "old.txt").read_text() == "old"
    # A signal between the flag and the mv: no copy, so the live environment stays where it is.
    other = tmp_path / "other"
    (other / "install" / "env").mkdir(parents=True)
    (other / "install" / "env" / "live.txt").write_text("live")
    result, _ = _finish(other, stopped="true", env_moved="true")
    assert (other / "install" / "env" / "live.txt").read_text() == "live"
    assert "couldn't move" not in result.stderr


def test_finish_leaves_the_node_alone_when_nothing_stopped_it(tmp_path):
    _, calls = _finish(tmp_path)
    assert calls == []


def test_finish_removes_the_marker_when_the_update_finished(tmp_path):
    install = tmp_path / "install"
    install.mkdir()
    (install / "update-in-progress").write_text("")
    (install / "agent.previous").write_text("old")
    _, calls = _finish(tmp_path, done_ok="true", stopped="true")
    assert not (install / "update-in-progress").exists()
    assert not (install / "agent.previous").exists()
    assert calls == []


def test_finish_puts_the_previous_login_item_back_when_stopped(tmp_path):
    install = tmp_path / "install"
    install.mkdir()
    (install / "agent.previous").write_text("old plist")
    (install / "agent.plist").write_text("new plist")
    _, calls = _finish(tmp_path, stopped="true")
    assert (install / "agent.plist").read_text() == "old plist"
    assert calls[-1].startswith("launchctl bootstrap")


def _replaced_app(tmp_path: Path, *, previous: bool) -> tuple[Path, Path]:
    """An install stopped mid-update with the new app in site-packages, with or without the last one's copy."""
    install = tmp_path / "install"
    site = install / "env" / "lib" / "python3.12" / "site-packages"
    site.mkdir(parents=True)
    (site / "app.txt").write_text("new")
    if previous:
        (site.parent / "site-packages.previous").mkdir()
        (site.parent / "site-packages.previous" / "app.txt").write_text("previous")
    (install / "update-in-progress").write_text("")
    (install / "agent.previous").write_text("old plist")
    return install, site


def test_finish_puts_the_previous_release_back_after_a_failure(tmp_path):
    install, site = _replaced_app(tmp_path, previous=True)
    _finish(tmp_path, stopped="true", app_replaced="true", site_packages=str(site))
    assert (site / "app.txt").read_text() == "previous"
    assert not (site.parent / "site-packages.previous").exists()
    assert not (install / "update-in-progress").exists()
    assert not (install / "agent.previous").exists()


def test_finish_keeps_the_marker_when_the_previous_release_cant_go_back(tmp_path):
    install, site = _replaced_app(tmp_path, previous=False)
    result, _ = _finish(tmp_path, stopped="true", app_replaced="true", site_packages=str(site))
    assert "couldn't put the previous release back" in result.stderr
    assert (install / "update-in-progress").exists()
    assert (install / "agent.previous").read_text() == "old plist"


def test_finish_swaps_a_rebuilt_environment_for_the_old_one(tmp_path):
    install = tmp_path / "install"
    for name, text in (("env", "new"), ("env.previous", "old")):
        (install / name).mkdir(parents=True)
        (install / name / f"{text}.txt").write_text(text)
    _finish(tmp_path, stopped="true", env_created="true", env_moved="true")
    assert [path.name for path in (install / "env").iterdir()] == ["old.txt"]
    assert not (install / "env.previous").exists()


def test_finish_removes_the_firewall_entry_this_run_added(tmp_path):
    _, calls = _finish(tmp_path, firewall_added="true", new_real_python="/new/python")
    assert calls == ["firewall_remove /new/python"]


@pytest.mark.parametrize(("listed", "allows"), [("", True), ("/old/python", False)], ids=["gone", "still-listed"])
def test_finish_lets_the_old_python_through_the_firewall_again(tmp_path, listed, allows):
    _, calls = _finish(tmp_path, listed=listed, stopped="true", listed_before="true", old_real_python="/old/python")
    assert ("allow_through_firewall /old/python" in calls) is allows


def _recovery(tmp_path: Path, *, previous_agent: str | None) -> Path:
    """Run the startup recovery block with a marker, a new login item and the last one's copy."""
    install = tmp_path / "install"
    (install / "env" / "lib" / "python3.12" / "site-packages").mkdir(parents=True)
    (install / "update-in-progress").write_text("")
    (install / "agent.plist").write_text("new plist")
    if previous_agent is not None:
        (install / "agent.previous").write_text(previous_agent)
    start = TEXT.index("recovery_stopped=false")
    block = TEXT[start : TEXT.index('rm -rf "$install_dir/wheels"')]
    script = f"""source ./_common.sh
install_dir="{install}"; env_dir="$install_dir/env"; previous_env="$install_dir/env.previous"
marker="$install_dir/update-in-progress"; previous_agent="$install_dir/agent.previous"
agent="$install_dir/agent.plist"; label=x
bootout_agent() {{ :; }}
{block}
echo "recovery_stopped=$recovery_stopped"
"""
    result = run_bash(script)
    assert result.returncode == 0, result.stderr
    (tmp_path / "out").write_text(result.stdout)
    return install


def test_recovery_puts_back_the_previous_login_item(tmp_path):
    install = _recovery(tmp_path, previous_agent="old plist")
    assert (install / "agent.plist").read_text() == "old plist"
    assert not (install / "agent.previous").exists()
    assert not (install / "update-in-progress").exists()
    assert "recovery_stopped=true" in (tmp_path / "out").read_text()


def test_recovery_removes_a_login_item_that_had_no_previous(tmp_path):
    install = _recovery(tmp_path, previous_agent=None)
    assert not (install / "agent.plist").exists()
    assert "recovery_stopped=false" in (tmp_path / "out").read_text()


@pytest.mark.parametrize(
    ("given", "installed", "port"),
    [("", "9700", "9700"), ("", "", "9494"), ("9800", "9700", "9800"), ("", "010", "10"), ("010", "", "10")],
    ids=["update-keeps", "first-install", "asked", "installed-decimal", "asked-decimal"],
)
def test_without_port_the_installed_node_keeps_its_port(given, installed, port):
    result = run_bash(
        f"""set -euo pipefail
source ./_common.sh
port="{given}"; old_port="{installed}"
{function_source(INSTALLER, "keep_port")}
keep_port
echo "$port"
"""
    )
    assert (result.returncode, result.stdout) == (0, f"{port}\n"), result.stderr


def test_the_port_is_settled_from_the_installed_node_before_it_is_used():
    read = TEXT.index('old_port="$(plutil')
    assert read < TEXT.index("\nkeep_port\n") < TEXT.index('health="http://127.0.0.1:$port')


def _lock(tmp_path: Path, lock: Path) -> object:
    return run_bash(f'set -euo pipefail\nsource ./_common.sh\none_at_a_time "{lock}"\necho went on; echo $$')


def test_a_second_install_stops_while_one_runs(tmp_path):
    lock = tmp_path / "install.lock"
    running = tmp_path / "install-worker.sh"
    running.write_text(f'echo $$ >"{lock}"\necho ready\nread -r _\n')
    with subprocess.Popen(["bash", str(running)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as first:
        assert first.stdout.readline() == "ready\n"
        result = _lock(tmp_path, lock)
        assert lock.read_text() == f"{first.pid}\n"
        first.communicate("\n")

    assert result.returncode == 1
    assert "Another install or removal of this node is running." in result.stderr
    assert "went on" not in result.stdout


@pytest.mark.parametrize("left", [None, "", "not a pid", "999999999", "another program"])
def test_a_lock_nobody_holds_is_taken_over(tmp_path, left):
    lock = tmp_path / "install.lock"
    if left is not None:
        lock.write_text(str(os.getpid()) if left == "another program" else left)

    result = _lock(tmp_path, lock)

    assert result.returncode == 0, result.stderr
    said, own = result.stdout.splitlines()
    assert said == "went on"
    held = lock if left is None else tmp_path / "install.lock.1"
    assert held.read_text() == f"{own}\n"
    assert not list(tmp_path.glob("*.new*"))


@pytest.mark.parametrize("stale", [False, True], ids=["free", "stale"])
def test_of_installers_started_at_once_only_one_goes_on(tmp_path, stale):
    lock = tmp_path / "install.lock"
    if stale:
        lock.write_text("999999999\n")
    installer = tmp_path / "install-worker.sh"
    # A slow ps lets every one of them see the same stale lock before any has taken it over.
    installer.write_text(
        'source ./_common.sh\nps() { command ps "$@"; local _status=$?; sleep 0.5; return "$_status"; }\n'
        f'one_at_a_time "{lock}"\necho went on\nread -r _\n'
    )
    bash = "/bin/bash" if sys.platform == "darwin" else "bash"
    runs = [
        subprocess.Popen(
            [bash, str(installer)],
            cwd=MACOS,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(6)
    ]
    try:
        # Every one has said what it does before any is let end: an ended one's lock is rightly free.
        said = [run.stdout.readline() for run in runs]
    finally:
        errors = [run.communicate("\n", timeout=BASH_TIMEOUT_S)[1] for run in runs]

    assert sorted(said) == [""] * 5 + ["went on\n"]
    assert sum("Another install or removal of this node is running." in error for error in errors) == 5


def test_a_lock_that_cant_be_written_stops_the_install(tmp_path):
    result = _lock(tmp_path, tmp_path / "missing" / "install.lock")

    assert result.returncode == 1
    assert "Couldn't write" in result.stderr
    assert "went on" not in result.stdout


def test_the_lock_is_held_before_an_interrupted_update_is_put_back():
    held = TEXT.index('one_at_a_time "$install_dir/install.lock"')
    assert TEXT.index("trap finish EXIT") < held < TEXT.index('if [[ -f "$marker" ]]; then')
    removal = (MACOS / "uninstall-worker.sh").read_text(encoding="utf-8")
    assert removal.index("one_at_a_time") < removal.index('bootout_agent "$label"')
