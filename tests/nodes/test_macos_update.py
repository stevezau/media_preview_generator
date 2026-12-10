"""install-worker.sh keeps the running node safe while it updates: rollback leftovers, the GitHub lookup, the firewall."""

from __future__ import annotations

import json
import os
import shutil
import stat
import sys
from pathlib import Path

import pytest

from tests.nodes.macos_sh import MACOS, function_source, run_bash

INSTALLER = MACOS / "install-worker.sh"
TEXT = INSTALLER.read_text(encoding="utf-8")

pytestmark = pytest.mark.skipif(sys.platform == "win32" or shutil.which("bash") is None, reason="needs a POSIX bash")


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


def _position(needle: str, start: int = 0) -> int:
    index = TEXT.find(needle, start)
    assert index >= 0, needle
    return index


def test_success_removes_the_marker_before_the_copies():
    done = _position("done_ok=true\n", _position("wait_healthy"))
    order = [
        _position('rm -f "$marker"', done),
        _position('rm -rf "$previous_env"', done),
        _position('firewall_remove "$old_real_python"', done),
        _position('"$micromamba" clean', done),
    ]
    assert order == sorted(order)


def test_marker_written_right_before_the_stop():
    trial = _position('"$py" "${trial[@]}"')
    write = _position(': >"$marker"')
    stopped = _position("stopped=true\n", write)
    assert trial < write < stopped
    assert TEXT[write:stopped].count("\n") <= 2


def test_clone_uses_preserving_copy():
    assert 'cp -Rpc "$site_packages"' in TEXT
    assert 'cp -Rp "$site_packages"' in TEXT
    assert 'cp -R "' not in TEXT
    assert 'cp -Rc "' not in TEXT


def test_firewall_readded_when_environment_rebuilt():
    rebuilt = _position('firewall_remove "$new_real_python" || true')
    assert rebuilt < _position('allow_through_firewall "$new_real_python"', rebuilt)
    assert "$keep_env" in TEXT[rebuilt - 200 : rebuilt]


def test_a_failed_update_restores_the_old_firewall_entry():
    finish = function_source(INSTALLER, "finish")
    assert 'allow_through_firewall "$old_real_python"' in finish
    assert finish.index('firewall_remove "$new_real_python"') < finish.index(
        'allow_through_firewall "$old_real_python"'
    )


def test_the_failure_switch_is_only_where_it_belongs():
    users = {
        path.relative_to(MACOS.parents[1]).as_posix()
        for path in MACOS.parents[1].rglob("*")
        if path.is_file()
        and ".git" not in path.parts
        and "node_modules" not in path.parts
        and path.suffix in {".sh", ".yml", ".py", ".md"}
        and "MPG_WORKER_TEST_FAIL_AFTER_STOP" in path.read_text(encoding="utf-8", errors="ignore")
    }
    assert users <= {
        "nodes/macos/install-worker.sh",
        ".github/workflows/macos-worker-node.yml",
        "tests/nodes/test_macos_update.py",
        "tests/nodes/test_macos_workflows.py",
    }
    assert "install-worker.sh" in {Path(u).name for u in users}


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


def _tag_commit(root: Path, token: str = "") -> object:
    script = f"""set -euo pipefail
repo=example/app
version=5.4.0
py="{sys.executable}"
{function_source(INSTALLER, "download")}
{function_source(INSTALLER, "json_object")}
{function_source(INSTALLER, "api_get")}
{function_source(INSTALLER, "tag_commit")}
sha="$(tag_commit)" && echo "$sha"
"""
    env = {**os.environ, "PATH": f"{root / 'bin'}:{os.environ['PATH']}", "GITHUB_TOKEN": token}
    return run_bash(script, env=env)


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
