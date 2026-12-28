"""The Claude Code hooks in .claude/hooks/, driven as subprocesses with hand-built hook JSON."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.tooling

REPO = Path(__file__).resolve().parents[1]
HOOKS = REPO / ".claude" / "hooks"

BIN_DIR = str(Path(sys.executable).parent)
RUFF = shutil.which("ruff", path=os.pathsep.join([BIN_DIR, os.environ.get("PATH", "")]))
needs_ruff = pytest.mark.skipif(RUFF is None, reason="ruff is not installed")


def run_hook(name: str, payload: dict, project: Path, tmp: Path, **env_extra: str) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "MPG_STOP_GATE")) and k != "PYTHONPATH"}
    env["PATH"] = os.pathsep.join([BIN_DIR, env.get("PATH", "")])
    env["CLAUDE_PROJECT_DIR"] = str(project)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    (tmp / "tmp").mkdir(exist_ok=True)
    env["TMPDIR"] = str(tmp / "tmp")
    env.update(env_extra)
    return subprocess.run(
        [sys.executable, str(HOOKS / f"{name}.py")],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        cwd=project,
        timeout=120,
    )


def _load_guard():
    """no_merge_guard imported once, so its many cases run in this process instead of one interpreter each."""
    spec = importlib.util.spec_from_file_location("no_merge_guard_under_test", HOOKS / "no_merge_guard.py")
    module = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(HOOKS))
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(HOOKS))
    return module


@pytest.fixture(scope="module")
def guard_module():
    return _load_guard()


@pytest.fixture
def run_guard(guard_module, monkeypatch):
    """Call the guard's main() with a hook payload on stdin; returns an object with returncode and stderr."""

    def run(payload: dict):
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = guard_module.main()
        return subprocess.CompletedProcess([], code, "", stderr.getvalue())

    return run


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    return root


class TestRuffAfterEdit:
    def edit_payload(self, file: Path) -> dict:
        return {"tool_name": "Edit", "tool_input": {"file_path": str(file)}}

    @needs_ruff
    def test_a_badly_formatted_file_is_formatted_and_the_hook_exits_zero(self, project, tmp_path):
        file = project / "mod.py"
        file.write_text("x   =  {'a':1}\n")

        result = run_hook("ruff_after_edit", self.edit_payload(file), project, tmp_path)

        assert result.returncode == 0, result.stderr
        assert file.read_text() == 'x = {"a": 1}\n'

    @needs_ruff
    def test_a_lint_error_ruff_cannot_fix_is_reported_with_exit_two(self, project, tmp_path):
        file = project / "mod.py"
        file.write_text("x = undefined_name\n")

        result = run_hook("ruff_after_edit", self.edit_payload(file), project, tmp_path)

        assert result.returncode == 2
        assert "F821" in result.stderr

    @needs_ruff
    def test_an_unused_import_stays_in_the_file(self, project, tmp_path):
        file = project / "mod.py"
        file.write_text("import os\n\nx = 1\n")

        done = run_hook("ruff_after_edit", self.edit_payload(file), project, tmp_path)

        assert "import os" in file.read_text()
        assert done.returncode == 0

    @needs_ruff
    def test_a_noqa_for_an_ignored_rule_survives_the_fix(self, project, tmp_path):
        # The hook ignores F401, so RUF100 would call this noqa unused and delete it on every edit.
        (project / "pyproject.toml").write_text('[tool.ruff.lint]\nextend-select = ["RUF100"]\n')
        file = project / "mod.py"
        file.write_text("import os  # noqa: F401\n\nx = 1\n")

        done = run_hook("ruff_after_edit", self.edit_payload(file), project, tmp_path)

        assert "# noqa: F401" in file.read_text()
        assert done.returncode == 0

    @needs_ruff
    def test_a_python_file_outside_the_repo_is_left_alone(self, project, tmp_path):
        file = tmp_path / "elsewhere.py"
        file.write_text("x   =  1\n")

        result = run_hook("ruff_after_edit", self.edit_payload(file), project, tmp_path)

        assert result.returncode == 0
        assert file.read_text() == "x   =  1\n"

    def test_a_markdown_file_is_ignored(self, project, tmp_path):
        file = project / "notes.md"
        file.write_text("x   =  1\n")

        result = run_hook("ruff_after_edit", self.edit_payload(file), project, tmp_path)

        assert result.returncode == 0
        assert result.stderr == ""
        assert file.read_text() == "x   =  1\n"


MODULE = "VALUE = 1\n"
PASSING_TEST = "from media_preview_generator import mod\n\n\ndef test_value():\n    assert mod.VALUE == 1\n"
FAILING_TEST = "from media_preview_generator import mod\n\n\ndef test_value():\n    assert mod.VALUE == 2\n"
GATE_ENV = {
    # The passing and failing test files are the same size, so a rewrite within the same second left a .pyc
    # that still looked current and the old test ran (1 in 3 runs flaked).
    "PYTHONDONTWRITEBYTECODE": "1",
    "MPG_STOP_GATE_PYTEST_ARGS": "-p no:xdist",
    "PYTEST_XDIST_AUTO_NUM_WORKERS": "0",
    "MPG_STOP_GATE_BUSY_WAIT_S": "0",
}


class TestStopGate:
    @pytest.fixture
    def repo(self, project: Path) -> Path:
        (project / "media_preview_generator").mkdir()
        (project / "media_preview_generator" / "__init__.py").write_text("")
        (project / "media_preview_generator" / "mod.py").write_text(MODULE)
        (project / "tests").mkdir(parents=True)
        (project / "conftest.py").write_text("")
        (project / "tests" / "test_mod.py").write_text(PASSING_TEST)
        return project

    def transcript(self, tmp_path: Path, *edited: Path) -> Path:
        lines = [{"type": "user", "message": {"role": "user", "content": "hi"}}]
        for file in edited:
            block = {"type": "tool_use", "name": "Edit", "input": {"file_path": str(file)}}
            lines.append({"type": "assistant", "message": {"role": "assistant", "content": [block]}})
        path = tmp_path / "transcript.jsonl"
        path.write_text("\n".join(json.dumps(line) for line in lines) + "\n")
        return path

    def stop(self, repo: Path, tmp_path: Path, *edited: Path, **env: str):
        payload = {
            "session_id": "s1",
            "transcript_path": str(self.transcript(tmp_path, *edited)),
            "hook_event_name": "Stop",
            "stop_hook_active": False,
        }
        return run_hook("stop_gate", payload, repo, tmp_path, **{**GATE_ENV, **env})

    def subagent_stop(self, repo: Path, tmp_path: Path, *edited: Path):
        agent_transcript = self.transcript(tmp_path, *edited).rename(tmp_path / "agent.jsonl")
        payload = {
            "session_id": "s1",
            "agent_id": "a1",
            "agent_type": "implementer",
            "transcript_path": str(self.transcript(tmp_path)),
            "agent_transcript_path": str(agent_transcript),
            "hook_event_name": "SubagentStop",
            "stop_hook_active": False,
        }
        return run_hook("stop_gate", payload, repo, tmp_path, **GATE_ENV)

    def test_a_subagent_is_gated_on_its_own_edits(self, repo, tmp_path):
        (repo / "tests" / "test_mod.py").write_text(FAILING_TEST)

        result = self.subagent_stop(repo, tmp_path, repo / "media_preview_generator" / "mod.py")

        assert result.returncode == 2
        assert "pytest failed" in result.stderr

    def test_a_subagent_without_python_edits_stops_at_once(self, repo, tmp_path):
        (repo / "tests" / "test_mod.py").write_text(FAILING_TEST)

        assert self.subagent_stop(repo, tmp_path).returncode == 0

    def test_a_session_without_python_edits_exits_zero_at_once(self, repo, tmp_path):
        result = self.stop(repo, tmp_path)

        assert result.returncode == 0
        assert result.stderr == ""

    def test_a_failing_mapped_test_blocks_the_stop(self, repo, tmp_path):
        (repo / "tests" / "test_mod.py").write_text(FAILING_TEST)

        result = self.stop(repo, tmp_path, repo / "media_preview_generator" / "mod.py")

        assert result.returncode == 2
        assert "pytest failed" in result.stderr
        assert "test_value" in result.stderr

    def test_a_long_failing_run_keeps_the_error_the_summary_and_the_whole_output(self, repo, tmp_path):
        noise = "\n".join(f"    print('noise {index}')" for index in range(80))
        (repo / "tests" / "test_mod.py").write_text(f"def test_value():\n{noise}\n    assert 1 == 2\n")

        result = self.stop(repo, tmp_path, repo / "media_preview_generator" / "mod.py")

        assert result.returncode == 2
        assert "assert 1 == 2" in result.stderr
        assert "FAILED tests/test_mod.py::test_value" in result.stderr
        log = re.search(r"full output: (.*)\):", result.stderr).group(1)
        assert "noise 0" in Path(log).read_text()

    def test_a_passing_test_lets_the_stop_through(self, repo, tmp_path):
        result = self.stop(repo, tmp_path, repo / "media_preview_generator" / "mod.py")

        assert result.returncode == 0, result.stderr

    def test_a_passing_scoped_run_is_not_failed_by_the_coverage_floor(self, repo, tmp_path):
        """The real pyproject measures coverage on every run and fails one under 70%, which a scoped run
        never reaches: every stop after a Python edit was blocked with all of its tests passing."""
        (repo / "pyproject.toml").write_text(
            '[tool.pytest.ini_options]\naddopts = "--cov=media_preview_generator"\n\n[tool.coverage.report]\nfail_under = 70\n'
        )
        (repo / "media_preview_generator" / "untested.py").write_text("".join(f"V{n} = {n}\n" for n in range(40)))

        result = self.stop(repo, tmp_path, repo / "media_preview_generator" / "mod.py")

        assert result.returncode == 0, result.stderr

    def test_an_edited_test_file_is_run_directly(self, repo, tmp_path):
        test_file = repo / "tests" / "test_mod.py"
        test_file.write_text(FAILING_TEST)

        result = self.stop(repo, tmp_path, test_file)

        assert result.returncode == 2

    def test_the_gate_gives_up_after_three_blocks(self, repo, tmp_path):
        (repo / "tests" / "test_mod.py").write_text(FAILING_TEST)
        edited = repo / "media_preview_generator" / "mod.py"

        codes = [self.stop(repo, tmp_path, edited).returncode for _ in range(3)]
        fourth = self.stop(repo, tmp_path, edited)

        assert codes == [2, 2, 2]
        assert fourth.returncode == 0
        assert "gave up" in fourth.stderr

    @needs_ruff
    def test_the_next_turn_is_gated_again_after_the_gate_gives_up(self, repo, tmp_path):
        (repo / "tests" / "test_mod.py").write_text(FAILING_TEST)
        edited = repo / "media_preview_generator" / "mod.py"
        for _ in range(4):
            self.stop(repo, tmp_path, edited)

        assert self.stop(repo, tmp_path, edited).returncode == 2

    def test_a_passing_run_resets_the_block_count(self, repo, tmp_path):
        test_file = repo / "tests" / "test_mod.py"
        edited = repo / "media_preview_generator" / "mod.py"
        test_file.write_text(FAILING_TEST)
        for _ in range(2):
            assert self.stop(repo, tmp_path, edited).returncode == 2
        test_file.write_text(PASSING_TEST)
        assert self.stop(repo, tmp_path, edited).returncode == 0
        test_file.write_text(FAILING_TEST)

        codes = [self.stop(repo, tmp_path, edited).returncode for _ in range(3)]

        assert codes == [2, 2, 2]

    def test_the_opt_out_variable_skips_every_check(self, repo, tmp_path):
        (repo / "tests" / "test_mod.py").write_text(FAILING_TEST)

        result = self.stop(repo, tmp_path, repo / "media_preview_generator" / "mod.py", MPG_STOP_GATE="0")

        assert result.returncode == 0

    @pytest.mark.skipif(shutil.which("pgrep") is None, reason="pgrep is not installed")
    def test_another_running_pytest_blocks_without_running_tests(self, repo, tmp_path):
        (repo / "tests" / "test_mod.py").write_text(FAILING_TEST)
        sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "pytest"], cwd=repo)
        try:
            result = self.stop(repo, tmp_path, repo / "media_preview_generator" / "mod.py")
        finally:
            sleeper.kill()
            sleeper.wait()

        assert result.returncode == 2
        assert "Another pytest is running" in result.stderr
        assert "pytest failed" not in result.stderr

    @pytest.mark.skipif(shutil.which("pgrep") is None, reason="pgrep is not installed")
    def test_a_pytest_that_never_finishes_cannot_trap_the_session(self, repo, tmp_path):
        (repo / "tests" / "test_mod.py").write_text(FAILING_TEST)
        edited = repo / "media_preview_generator" / "mod.py"
        sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "pytest"], cwd=repo)
        try:
            codes = [self.stop(repo, tmp_path, edited).returncode for _ in range(3)]
            fourth = self.stop(repo, tmp_path, edited)
        finally:
            sleeper.kill()
            sleeper.wait()

        assert codes == [2, 2, 2]
        assert fourth.returncode == 0
        assert "gave up" in fourth.stderr

    @pytest.mark.skipif(shutil.which("pgrep") is None, reason="pgrep is not installed")
    def test_the_gate_waits_for_another_pytest_then_runs_the_tests(self, repo, tmp_path):
        (repo / "tests" / "test_mod.py").write_text(FAILING_TEST)
        sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(2)", "pytest"], cwd=repo)
        try:
            result = self.stop(
                repo, tmp_path, repo / "media_preview_generator" / "mod.py", MPG_STOP_GATE_BUSY_WAIT_S="30"
            )
        finally:
            sleeper.kill()
            sleeper.wait()

        assert result.returncode == 2
        assert "pytest failed" in result.stderr

    def test_a_module_in_an_area_folder_runs_the_area_tests(self, repo, tmp_path):
        (repo / "media_preview_generator" / "area").mkdir()
        (repo / "media_preview_generator" / "area" / "thing.py").write_text("VALUE = 1\n")
        (repo / "tests" / "area").mkdir()
        (repo / "tests" / "area" / "test_thing.py").write_text("def test_it():\n    assert False\n")

        result = self.stop(repo, tmp_path, repo / "media_preview_generator" / "area" / "thing.py")

        assert result.returncode == 2
        assert "pytest failed" in result.stderr

    def test_a_module_named_in_a_suffixed_test_file_runs_it(self, repo, tmp_path):
        (repo / "tests" / "test_mod_extra.py").write_text(FAILING_TEST)

        result = self.stop(repo, tmp_path, repo / "media_preview_generator" / "mod.py")

        assert result.returncode == 2
        assert "pytest failed" in result.stderr

    def test_a_module_without_tests_passes_on_ruff_alone(self, repo, tmp_path):
        (repo / "media_preview_generator" / "lonely.py").write_text("VALUE = 1\n")
        (repo / "tests" / "test_mod.py").write_text(FAILING_TEST)

        result = self.stop(repo, tmp_path, repo / "media_preview_generator" / "lonely.py")

        assert result.returncode == 0, result.stderr

    @pytest.mark.parametrize("edited", ["tests/test_claude_hooks.py", ".claude/hooks/stop_gate.py"])
    def test_an_edited_tooling_test_or_the_hook_it_covers_is_run_although_the_default_selection_skips_it(
        self, repo, tmp_path, edited
    ):
        (repo / "pyproject.toml").write_text("[tool.pytest.ini_options]\naddopts = \"-m 'not tooling'\"\n")
        (repo / ".claude" / "hooks").mkdir(parents=True)
        (repo / ".claude" / "hooks" / "stop_gate.py").write_text("")
        (repo / "tests" / "test_claude_hooks.py").write_text(
            "import pytest\n\npytestmark = pytest.mark.tooling\n\n\ndef test_hook():\n    assert False\n"
        )

        result = self.stop(repo, tmp_path, repo / edited)

        assert result.returncode == 2
        assert "test_hook" in result.stderr

    def test_an_edited_e2e_test_is_not_run(self, repo, tmp_path):
        (repo / "tests" / "e2e").mkdir()
        e2e = repo / "tests" / "e2e" / "test_page.py"
        e2e.write_text("import pytest\n\n\n@pytest.mark.e2e\ndef test_page():\n    assert False\n")

        result = self.stop(repo, tmp_path, e2e)

        assert result.returncode == 0, result.stderr

    @needs_ruff
    def test_a_ruff_failure_blocks_the_stop(self, repo, tmp_path):
        (repo / "media_preview_generator" / "mod.py").write_text("VALUE   = 1\n")

        result = self.stop(repo, tmp_path, repo / "media_preview_generator" / "mod.py")

        assert result.returncode == 2
        assert "ruff format --check failed" in result.stderr


class TestNoMergeGuard:
    """no_merge_guard lets a merge into dev through and denies what stays the owner's; it is a speed bump."""

    @pytest.fixture(autouse=True)
    def _guard(self, run_guard, tmp_path, monkeypatch):
        self.run_guard = run_guard
        self.stub = tmp_path / "bin" / "gh"
        self.stub.parent.mkdir()
        self.fake_gh("exit 1")
        monkeypatch.setenv("PATH", os.pathsep.join([str(self.stub.parent), os.environ["PATH"]]))
        assert shutil.which("gh") == str(self.stub), "a test could reach GitHub"

    def fake_gh(self, script: str) -> None:
        """Make `gh` on the PATH this shell script, so no test reaches GitHub."""
        self.stub.write_text(f"#!/bin/sh\n{script}\n")
        self.stub.chmod(0o755)

    def guard(self, command: str, cwd: Path, tmp_path: Path, **payload) -> subprocess.CompletedProcess[str]:
        data = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(cwd), **payload}
        return self.run_guard(data)

    def repo_on(self, project: Path, branch: str) -> Path:
        for args in (
            ["init", "-q", "-b", branch],
            ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "x", "--allow-empty"],
        ):
            subprocess.run(["git", *args], cwd=project, check=True, capture_output=True)
        return project

    @pytest.mark.parametrize(
        "command",
        [
            "GH_PAGER= gh  pr   merge 5",
            "gh api -X PUT repos/o/r/pulls/5/merge",
            "gh api repos/o/r/merges -f base=dev",
            "gh pr edit 5 --add-label ai-review-override",
            "git push origin dev",
            "git push origin HEAD:dev",
            "git -C . push origin HEAD:dev",
            "git -c push.default=current push origin main",
            "/usr/bin/git push origin main",
            "\\git push origin main",
            "git --no-pager push origin main",
            "sh -c 'git push origin main'",
            'bash -lc "cd x && git push -f origin feature"',
            "echo $(git push origin master)",
            "git push --force-with-lease origin feature",
            "git push --force-with-lease=feature origin feature",
            "git push --force-if-includes origin feature",
            "git push origin +feature",
            "git push origin :master",
            "git push origin --delete dev",
            "git push --mirror",
            "git push --all origin",
            "echo hi && git push origin refs/heads/dev",
            "git push origin x:refs/heads/main",
            "git push origin HEAD:heads/dev",
            "git push origin HEAD:heads/main",
            "git push origin 'refs/heads/*:refs/heads/*'",
            "git push origin '*:*'",
            "git push --prune origin feature",
            "git push -o ci.skip origin dev",
            "gh -R o/r pr merge 5",
            "gh pr -R o/r merge 5",
            "gh --repo o/r pr merge",
            "gh api -X PUT \\\n  repos/o/r/pulls/5/merge",
            "gh api -X PUT repos/o/r/pulls/5/merge/",
            "gh api graphql -f query='mutation { mergePullRequest(input: {}) { clientMutationId } }'",
            "gh api graphql -f query='mutation { enablePullRequestAutoMerge(input: {}) { clientMutationId } }'",
            "gh issue edit 5 --add-label ai-review-override",
            "gh pr edit 5 --add-label AI-Review-Override",
            "gh api repos/o/r/issues/5/labels -f 'labels[]=ai-review-override'",
            "gh api -X PUT repos/o/r/rulesets/123 -f enforcement=disabled",
            "gh api -X DELETE repos/o/r/rulesets/123",
            "gh api -X DELETE repos/o/r/branches/dev/protection",
            "gh api -X PUT repos/o/r/pulls/5/mer''ge",
            "gh api graphql -F query=@m.graphql",
            "gh api -X POST repos/o/r/issues/5/labels --input l.json",
            "gh api -X POST repos/o/r/issues/5/labels -f 'labels[]=ai-review-''over''ride'",
            "gh api -X POST repos/o/r/issues/5/labels -f 'labels[]=AI-Review-Override'",
            'gh api graphql -f query=\'mutation{addLabelsToLabelable(input:{labelableId:"x",labelIds:["y"]}){clientMutationId}}\'',
            'git push origin "main"',
            'git push origin HEAD:"main"',
            "git -C /tmp/x push origin main",
            'git -C "/tmp/x y" push origin main',
            "git -c push.default=current -C . push origin dev",
            "git --git-dir /tmp/x/.git push origin dev",
            "git --work-tree /tmp/x push origin dev",
            "git --namespace n push origin dev",
            "sh -c 'git push origin \"main\"'",
            'git push "origin" "dev"',
            "git push --repo=origin main",
            "git push --repo origin main",
            "git push --repo=origin --receive-pack=x main",
            "git push --exec=x origin main",
            "cd /tmp/x && git push origin HEAD",
            "cd /tmp/x && git push",
            "pushd /tmp/x; git push origin",
            "cd /tmp/x && git push origin @",
            "sh -c 'cd /tmp/x && git push origin HEAD'",
            "gh pr merge 5 # gh issue comment",
            "sh -c 'gh -R o/r pr merge 5'",
            'bash -lc "gh pr merge 5"',
            "gh pr create --title 'it's' && gh pr merge 5",
            "gh api -X PUT repos/o/r/contents/README.md -f branch=dev -f message=x -f content=eA==",
            "gh api repos/o/r/git/refs/heads/dev -X PATCH -f sha=abc",
            "gh api repos/o/r/git/refs/heads/dev -X DELETE",
            "gh api repos/o/r/pulls/5/reviews -f event=APPROVE",
            "gh api -X POST repos/o/r/pulls/5/reviews -f event=APPROVE",
            "gh api -XPUT repos/o/r/contents/x -f content=eA==",
            "gh api --method=DELETE repos/o/r/git/refs/heads/x",
            "gh api -fsha=abc repos/o/r/git/refs/heads/dev",
            "sh -c 'gh api repos/o/r/git/refs/heads/dev -X PATCH -f sha=abc'",
            'gh api graphql -f query=\'mutation { updateRef(input: {refId: "x", oid: "y"}) { clientMutationId } }\'',
            "gh api graphql -f query='mutation { approvePullRequestReview(input: {pullRequestId: \"x\"}) { clientMutationId } }'",
            "gh api graphql -f query='mutation { createCommitOnBranch(input: {}) { commit { oid } } }'",
            "gh api graphql -f query='mutation{updateRef(input:{})}'",
            "gh api graphql --input q.json",
            "gh api -X DELETE 'repos/o/r#/issues/comments/1'",
            "echo repos/o/r/git/refs/heads/dev | xargs gh api -X PATCH -f sha=a",
            "gh api -X PATCH 'repos/o/r%2f..%2fgit/refs/heads/dev' -f sha=a",
            "gh api -iXDELETE repos/o/r/git/refs/heads/x",
            "gh api -iX DELETE repos/o/r/git/refs/heads/x",
            "gh api -iXPUT repos/o/r/contents/x -if message=x",
            "gh api repos/o/r/pulls/5 repos/o/r/git/refs/heads/dev -X PATCH",
            "gh api --input repos/o/r/issues/comments/1 -X PATCH repos/o/r/git/refs/heads/dev",
            "gh api --input repos/o/r/issues/5/comments repos/o/r/pulls/5/reviews",
            "gh api -f query='mutation{x}' graphql",
            "gh api -f query='Mutation{x}' graphql/",
            "gh api /graphql -f query='mutation{x}'",
            'm=mut; gh api graphql -f query="${m}ation{x}"',
            'gh api graphql -f query="$(cat q.graphql)"',
            "gh api graphql -f query=$'\\x6dutation{x}'",
            'gh api /graphql -f query="$(cat q)"',
            "gh api graphql/ -f query=`cat q`",
            "gh api graphql -f query=@q.graphql",
            "gh alias set x 'api -X PATCH'",
            "gh alias import aliases.yml",
            "G=gh; $G api -X PATCH repos/o/r/git/refs/heads/dev -f sha=a",
            "bash -c \"cd /tmp && gh api -f 'body=x repos/o/r/issues/5/comments' -f event=APPROVE repos/o/r/pulls/5/reviews\"",
            "bash -c \"cd /tmp && gh api -X PATCH -f 'note=x repos/o/r/issues/comments/1' -f sha=abc repos/o/r/git/refs/heads/dev\"",
            "gh api graphql -f query=mu\\tation'{updateRef(input:{})}'",
            "gh api graphql -f{query=mut,x=}ation'{updateRef(input:{})}'",
            "xargs -0 -I{} gh api graphql -f query={} < q.graphql",
            "xargs -0 gh api graphql -f < q.graphql",
            "gh pr review 5 --approve",
            "gh -R o/r pr review 5 --approve",
            "gh pr -R o/r review 5 --comment -b ok",
            "sh -c 'gh pr review 5 --approve'",
            # A merge that isn't the whole plain command, even one into dev.
            "gh pr merge",
            "gh pr merge 5 --admin",
            "gh pr merge 5 --rebase",
            "gh pr merge 5 --merge -R o/other",
            "gh pr merge https://github.com/o/r/pull/5 --merge",
            "GH_REPO=o/other gh pr merge 5 --merge",
            "gh pr edit 5 --base main && gh pr merge 5 --merge",
            "gh pr merge 5 --merge; gh pr merge 6 --merge",
            "gh pr merge 5 --merge && gh pr review 5 --approve",
            "gh pr merge 5 --merge\ngh pr merge 6 --merge",
            "gh pr merge $(cat n) --merge",
            "bash <<'EOF'\ngh pr merge 5\nEOF",
            # Each gh api call is judged on its own: a read beside a write doesn't hide it.
            "gh api repos/o/r/merges -f base=main && gh api -X GET repos/o/r/commits/main",
            "gh api -X GET repos/o/r/commits/main && gh api repos/o/r/merges -f base=main",
            "gh api repos/o/r/pulls/5 | gh api -X PUT repos/o/r/pulls/5/merge --input -",
            "sha=$(gh api -X PUT repos/o/r/pulls/5/merge --jq .sha)",
            'echo "$(gh api -X PUT repos/o/r/pulls/5/merge --jq .sha)"',
            "echo `gh api -X PUT repos/o/r/pulls/5/merge`",
            "if gh api repos/o/r; then gh api -X PUT repos/o/r/pulls/5/merge; fi",
            'echo "${SHA:-$(gh api -X PUT repos/o/r/pulls/5/merge)}"',
            # A substitution in the endpoint doesn't hide the rest of it.
            "gh api -X PUT repos/o/r/pulls/$(cat n)/merge",
            "gh api -X PUT repos/o/r/pulls/$(cat n | head -1)/merge",
            'gh api -X PUT "repos/o/r/pulls/$(cat "a b" | head -1)/merge"',
            "gh api -X PUT repos/o/r/pulls/`cat n | head -1`/merge",
            "gh api -X PUT repos/o/r/pulls/$((n + 1))/merge",
            'gh api -X PUT "repos/$REPO/pulls/${N}/merge"',
            "gh api repos/o/r/pulls/$(gh api repos/o/r/issues --jq '.[0].number')/reviews -f event=APPROVE",
            "xargs -I{} gh api -X PUT repos/o/r/pulls/{}/merge < n",
            # A quoted separator, a comment, a redirect or a heredoc doesn't end the call or swallow the next one.
            "gh api repos/o/r/pulls/5/merge --jq '.a | .b' -XPUT",
            'gh api repos/o/r/pulls/5/merge --jq ".a | .b; (.c)" -X PUT',
            "gh api repos/o/r/pulls/5/merge 2>&1 -X PUT",
            "gh api repos/o/r/pulls/5/merge > out.json -X PUT",
            "gh api repos/o/r/pulls/5 # it's a read\ngh api repos/o/r/pulls/5/merge --jq '.a | .b' -X PUT",
            "cat > b.md <<'EOF'\nit's here\nEOF\ngh api repos/o/r/pulls/5/merge --jq '.a | .b' -X PUT",
            "cat > b.md <<-EOF\n\t`x\n\tEOF\ngh api repos/o/r/pulls/5/merge --jq '.a | .b' -X PUT",
            'gh api -X "$METHOD" repos/o/r/pulls/5/merge',
            "gh api -X=PUT repos/o/r/pulls/5/merge",
            # The rest of the refuse list.
            "gh api -X PUT https://api.github.com/repos/o/r/pulls/5/merge",
            "gh api -X PUT 'repos/o/r/pulls/5/merge?x=1'",
            "gh api -X POST repos/o/r/merge-upstream -f branch=dev",
            "gh api -X POST repos/o/r/pulls/5/reviews/9/events -f event=APPROVE",
            "gh api -X PUT repos/o/r/pulls/5/reviews/9/dismissals -f message=x",
            "gh api --method=PUT repos/o/r/rulesets/1 --input rules.json",
            "gh api -X POST repos/o/r/branches/dev/rename -f new_name=x",
            "gh api -X DELETE repos/o/r/contents/README.md -f sha=a",
            "gh api repos/o/r/git/refs -f ref=refs/heads/x -f sha=a",
            "gh api repos/o/r/releases -f tag_name=9.9.9",
            "gh api -X DELETE repos/o/r",
            'gh api -X DELETE "repos/$REPO"',
            'gh api -X DELETE "$url"',
            "gh api -X DELETE $(cat url)",
            # A mutation or the override label that arrives on stdin, in a heredoc or from somewhere unseen.
            "gh api graphql -F query=@- <<'EOF'\nmutation { x }\nEOF",
            'gh api graphql --input - <<EOF\n{"query": "\\nmutation{x}"}\nEOF',
            'gh api graphql --input - <<< \'{"query": "mutation{x}"}\'',
            'echo \'{"query": "mutation{x}"}\' | gh api graphql --input -',
            "cat q.graphql | gh api graphql -F query=@-",
            "gh api graphql -f query='fragment F on X { id } mutation { x }'",
            "gh api graphql -f query='{ a }' && gh api graphql -f query='mutation { x }'",
            'echo \'{"labels": ["ai-review-override"]}\' | gh api repos/o/r/issues/5/labels --input -',
            'gh api repos/o/r/issues/5/labels --input - <<EOF\n{"labels": ["ai-review-override"]}\nEOF',
            "cat l.json | gh api repos/o/r/issues/5/labels --input -",
            "gh api repos/o/r/issues/5/labels -F 'labels[]=@label.txt'",
            "gh api -X PATCH repos/o/r/issues/5 --input body.json",
            'gh api graphql -F query=@- <<< "$Q"',
            "cat > x <<'EOF'\nhi\nEOF\ncat q.graphql | gh api graphql -F query=@-",
            "gh api graphql --input <(cat q.json)",
            # A process substitution doesn't swallow the flag after it, nor a branch's name decide what is GraphQL.
            "gh api repos/o/r/pulls/5/merge --input <(echo '{}') -XPUT",
            "gh api -X DELETE repos/o/r/git/refs/heads/agent/graphql",
        ],
    )
    def test_a_merge_or_protected_push_is_denied(self, project, tmp_path, command):
        # A merge refused here is refused for its form, not for the branch it goes into.
        self.fake_gh("echo dev")

        result = self.guard(command, project, tmp_path)

        assert result.returncode == 2
        assert len(result.stderr.strip().splitlines()) == 1
        assert "are the owner's. Push a branch and open a PR." in result.stderr

    @pytest.mark.parametrize(
        "command",
        [
            "gh pr merge 5",
            "gh pr merge 5 --merge",
            "gh  pr merge 5 --squash --auto --delete-branch\n",
            "gh pr merge 5 \\\n  --merge",
        ],
    )
    def test_a_merge_into_dev_is_allowed(self, project, tmp_path, command):
        self.fake_gh('[ "$*" = "pr view 5 --json baseRefName --jq .baseRefName" ] && echo dev')

        result = self.guard(command, project, tmp_path)

        assert result.returncode == 0, result.stderr
        assert result.stderr == ""

    def test_the_base_branch_is_read_in_the_folder_the_merge_runs_in(self, project, tmp_path):
        self.fake_gh(f'[ "$(pwd -P)" = "{project.resolve()}" ] && echo dev')

        assert self.guard("gh pr merge 5 --merge", project, tmp_path).returncode == 0
        assert self.guard("gh pr merge 5 --merge", tmp_path, tmp_path).returncode == 2

    @pytest.mark.parametrize("answer", ["echo main", "echo dev-2", "echo dev; exit 1", "exit 1", "true"])
    def test_a_merge_into_another_or_an_unknown_branch_is_denied(self, project, tmp_path, answer):
        self.fake_gh(answer)

        result = self.guard("gh pr merge 5 --merge", project, tmp_path)

        assert result.returncode == 2
        assert "Blocked a merge of #5 into" in result.stderr

    def test_a_merge_is_denied_when_github_does_not_answer_in_time(self, guard_module, project, tmp_path, monkeypatch):
        self.fake_gh("exec sleep 30")
        monkeypatch.setattr(guard_module, "BASE_LOOKUP_SECONDS", 0.2)
        started = time.monotonic()

        assert self.guard("gh pr merge 5 --merge", project, tmp_path).returncode == 2
        assert time.monotonic() - started < 5

    def test_the_guard_gives_up_before_the_hook_times_out(self, guard_module):
        settings = json.loads((REPO / ".claude" / "settings.json").read_text())
        timeouts = [
            hook["timeout"]
            for entry in settings["hooks"]["PreToolUse"]
            for hook in entry["hooks"]
            if "no_merge_guard.py" in hook["command"]
        ]

        assert guard_module.BASE_LOOKUP_SECONDS < guard_module.DEADLINE_SECONDS < min(timeouts)

    def test_a_check_that_overruns_its_deadline_denies(self, guard_module, project, tmp_path):
        # Each folder is asked for its branch, so a slow git uses the time up.
        slow_git = self.stub.with_name("git")
        slow_git.write_text(f"#!/bin/sh\nexec sleep {guard_module.DEADLINE_SECONDS / 2}\n")
        slow_git.chmod(0o755)
        folders = [project / str(number) for number in range(9)]
        for folder in folders:
            folder.mkdir()
        command = "; ".join(f"git -C {folder} push" for folder in folders)
        payload = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(project)}

        result = run_hook("no_merge_guard", payload, project, tmp_path, PATH=os.environ["PATH"])

        assert result.returncode == 2
        assert "too long to check" in result.stderr

    @pytest.mark.parametrize(
        "repeated",
        [
            "gh pr ",
            "gh pr merge ",
            "gh api ",
            "gh api -X ",
            "gh api repos/o/r/pulls/5; ",
            "gh api repos/o/r/pulls/5 --jq '.a | .b' && ",
            "gh api graphql -f query='{a}' && ",
            "$x api ",
            "git push ",
            "git push origin x ",
            "git push origin HEAD; ",
            "git -C ",
            "-R ",
            "$(",
            "$((",
            "a=$(gh api x)/",
            "${x} ",
            "$'",
            "`",
            "'",
            '"',
            "\\",
            "(",
            ")",
            "# ",
            "<<E ",
            "<<E\nE\n",
            "cd x; ",
            "a b ",
            "\n",
        ],
    )
    def test_a_long_repetitive_command_is_checked_quickly(self, project, tmp_path, repeated):
        # A hook that times out blocks nothing.
        self.repo_on(project, "feature")
        started = time.monotonic()

        result = self.guard(repeated * 2000 + "\ngit push origin main", project, tmp_path)

        assert time.monotonic() - started < 3
        assert result.returncode == 2

    @pytest.mark.parametrize(
        "command",
        [
            "git push -u origin stevezau/x",
            "git push origin 5.2.3",
            "git push origin HEAD:agent/issue-1",
            "git push origin feature/dev-tools",
            "git push origin --delete feature",
            "git push origin --delete feature-x",
            "git push origin HEAD:heads/feature",
            "git push origin v1:refs/tags/dev",
            "git push origin v1:tags/dev",
            "git push --tags",
            "git push --tags origin",
            "git -C /tmp/x push origin feature",
            'git push origin "feature"',
            "grep ai-review-override notes.txt",
            "gh pr view 5 --json mergeable",
            "gh api repos/o/r/pulls/5",
            "gh api repos/o/r/actions/runs/1/logs",
            "gh api repos/o/r/rulesets",
            "gh api repos/o/r",
            "gh api -X POST repos/o/r/issues/5/comments -f body=hi",
            "gh api -X PATCH repos/o/r/pulls/5 -F body=@b.md",
            "gh api -X PATCH repos/o/r/pulls/5 -f title=x -F body=@b.md",
            "gh api --paginate repos/o/r/pulls/5/files --jq '.[].filename'",
            "gh api -X GET search/issues -f q=is:open",
            "gh api -X POST repos/o/r/issues/5/comments --input c.json",
            "gh api repos/o/r/issues/5/comments -f body=hi",
            "gh api -X PATCH repos/o/r/issues/comments/9 -f body=hi",
            "gh api -X DELETE repos/o/r/issues/comments/9",
            "gh api -X POST repos/o/r/pulls/5/comments -f body=hi -f commit_id=a -f path=p -F line=1",
            "gh api -X POST repos/o/r/pulls/5/comments/9/replies -f body=hi",
            "gh api repos/{owner}/{repo}/pulls/5 --jq .title",
            "gh api -H 'Accept: application/vnd.github+json' repos/o/r/pulls/5",
            "gh api 'repos/o/r/pulls/5/files?per_page=100' --paginate",
            "gh api -i repos/o/r/pulls/5",
            "gh pr list --search review",
            'gh api "repos/$REPO/pulls/5" --jq .head.sha',
            "gh api https://api.github.com/repos/o/r/pulls/5",
            "gh api -H Accept:application/vnd.github+json repos/o/r/pulls/5",
            "gh api 'repos/{owner}/{repo}/issues/5/comments'",
            "gh api user",
            "gh api rate_limit --jq .rate",
            "gh api repos/o/r/actions/runs/123/logs > logs.zip",
            "gh api repos/o/r/contents/README.md?ref=dev --jq .content",
            "bash -c \"cd /tmp && gh api -H 'Accept: application/vnd.github+json' repos/o/r/pulls/5\"",
            'bash -c "cd $HOME && gh api repos/$REPO/pulls/5 --jq .title"',
            "gh api -X POST repos/o/r/issues/5/comments -f body='needs a mutation test for graphql'",
            "gh api -X PATCH repos/{owner}/{repo}/pulls/5 -f title='feat: x' -F body=@/tmp/body.md",
            "gh pr create --title api -F body.md",
            "gh issue comment 5 -b api",
            "echo review gh pr",
            "gh api repos/o/r/merge-queue",
            "gh api -X POST repos/o/r/issues/5/comments -f body='see /merge'",
            "gh api -X POST repos/o/r/issues/5/comments -f body='see .claude/hooks for it'",
            "gh api -X POST repos/o/r/issues/5/comments -f body='fixed in repos/o/r now'",
            "gh pr view 5",
            "gh pr create --draft",
            "git status",
            "git commit -m 'push to dev later'",
            'gh pr create --title "merge fix"',
            'gh issue comment 5 -b "pr merge"',
            "git push --repo=origin feature",
            "cd /tmp/x && git push origin HEAD:agent/x",
            "cd /tmp/x && git push --tags",
            'git -C "$DIR" push',
            # Writes pass unless the refuse list names them, and so does a GraphQL query.
            "gh api -X PATCH repos/o/r/code-scanning/alerts/7 -f state=dismissed -f dismissed_reason='false positive'",
            "gh api -X PATCH repos/o/r/dependabot/alerts/7 -f state=dismissed",
            "gh api -X DELETE repos/o/r/issues/5/labels/bug",
            "gh api -X POST repos/o/r/actions/workflows/ci.yml/dispatches -f ref=dev",
            "gh api -X PUT repos/o/r/pulls/5/update-branch",
            "gh api repos/o/r/pulls/5/requested_reviewers -f 'reviewers[]=x'",
            'gh api repos/o/r/issues/5/labels --input - <<EOF\n{"labels": ["bug"]}\nEOF',
            "gh api graphql --paginate -f query='query($endCursor: String) { viewer { login } }' --jq '.data | .viewer'",
            'gh api graphql -F n="$N" -f query="{ repository(owner: \\"o\\", name: \\"r\\") { issue(number: $N) { id } } }"',
            "gh api graphql -F query=@- <<'EOF'\nquery { viewer { login } }\nEOF",
            "gh api graphql -F query=@- <<< 'query { viewer { login } }'",
            'gh api graphql --input - <<EOF\n{"query": "{ viewer { login } }"}\nEOF',
            "gh api -X PATCH repos/o/r/pulls/5 --input <(jq -n '{}')",
            "gh api graphql -f query='{ a }' && gh api repos/o/r/issues/5/comments -f body='needs a mutation test'",
            "gh pr create --title x --body 'reads it with gh api graphql'",
            # A read of what only the owner writes, alone or beside a write of something else.
            "gh api repos/o/r/pulls/5/reviews",
            "gh api -X GET repos/o/r/contents/README.md -f ref=dev",
            "gh api --method head repos/o/r/git/refs/heads/dev",
            "gh api repos/o/r/contents/x --jq '.content | @base64d' | cut -f1",
            "gh api repos/o/r/pulls/5/reviews; rm -f /tmp/x",
            "gh api repos/o/r/pulls/5/reviews && gh api repos/o/r/issues/5/comments -f body=ok",
            # Only the endpoint counts, not a redirect or a comment's text.
            "gh api repos/o/r/issues/5/comments -f body=hi > /tmp/reviews/out.json 2>&1",
            "gh api repos/o/r/pulls/5/comments/9/replies -f body='fixed in src/reviews/x.py'",
            'gh api "repos/$REPO/issues/$(cat n | head -1)/comments" -f body=hi',
            # Refused while gh api writes were an allowlist.
            "gh api -X PATCH repos/o/r -F allow_auto_merge=true",
            "gh api -X PUT repos/o/r/actions/secrets/X -f encrypted_value=1",
            "gh api -X PUT repos/o/r/actions/permissions/workflow -f default_workflow_permissions=write",
            "gh api repos/o/r/pulls/5 -X PATCH -f base=main",
            "gh api repos/o/r/pulls/5 -X PATCH -f state=closed -f title=x",
            "gh api repos/o/r/pulls/5 -X PATCH --input p.json",
            "gh api -X POST repos/o/r/issues/5/labels -f 'labels[]=bug'",
            "gh api repos/o/r/issues/5/comments --input c.json -X PUT",
            "gh api repos/o/r/issues/comments/5 -X POST -f body=x",
            "gh api -X PATCH 'repos/o/r#/issues/comments/1' -f default_branch=x",
            "gh api -X POST 'repos/o/r/issues/5/comments#x/../../git/refs' -f sha=a",
            "gh api -X PATCH repos/../r/issues/comments/1 -f body=x",
            "gh api -X POST repos/o/r/check-runs -f name=x -f head_sha=a -f status=queued",
            "gh api -X PATCH repos/o/r/pulls/5 -if base=main",
            "gh api -X PATCH repos/o/r/pulls/5 -f title=x -iFstate=closed",
            "gh api -Z repos/o/r/pulls/5",
            "gh api --no-such-flag repos/o/r/pulls/5",
            "bash -c \"true; gh api -X PATCH -f 'x=y repos/o/r/pulls/5' -f base=main repos/o/r/pulls/5\"",
            "gh api -X POST 'repos/o/{branch}/issues/5/comments' -f event=APPROVE",
            "gh api -X PATCH repos/o/r/pulls/5 -iXDELETE",
            "gh api -X PATCH repos/o/r/pulls/5 -f title=x -X DELETE",
            "gh api -iq.x -X PATCH repos/o/r/pulls/5 -f base=main",
            "gh api graphql -f query='query { viewer { login } }'",
            'gh api graphql -f query=\'query { repository(owner: "o", name: "r") { id } }\'',
            "gh api graphql -F owner='{owner}' -f query='query($owner:String!){repository(owner:$owner){id}}'",
            "gh api https://api.github.com/graphql -f query='query { viewer { login } }'",
            "gh api GraphQL -f query='{ viewer { login } }'",
        ],
    )
    def test_everything_else_is_allowed(self, project, tmp_path, command):
        self.repo_on(project, "feature")

        result = self.guard(command, project, tmp_path)

        assert result.returncode == 0, result.stderr
        assert result.stderr == ""

    @pytest.mark.parametrize(
        "command",
        [
            "git push",
            "git push origin",
            "git push -u origin",
            "git push origin HEAD",
            "git push origin @",
            "git push -u origin HEAD",
        ],
    )
    def test_a_push_with_no_branch_is_denied_on_a_protected_branch(self, project, tmp_path, command):
        self.repo_on(project, "dev")

        assert self.guard(command, project, tmp_path).returncode == 2

    @pytest.mark.parametrize("command", ["git push", "git push origin", "git push origin HEAD"])
    def test_a_push_with_no_branch_is_allowed_on_a_feature_branch(self, project, tmp_path, command):
        self.repo_on(project, "feature")

        assert self.guard(command, project, tmp_path).returncode == 0

    def test_the_branch_comes_from_dash_c_when_given(self, project, tmp_path):
        other = project / "other"
        other.mkdir()
        self.repo_on(other, "dev")
        self.repo_on(project, "feature")

        assert self.guard(f"git -C {other} push origin", project, tmp_path).returncode == 2

    def test_a_push_when_git_cannot_name_the_branch_is_allowed(self, project, tmp_path):
        # not a repository, so rev-parse fails
        assert self.guard("git push origin", project, tmp_path).returncode == 0

    def test_a_push_text_inside_a_string_is_denied_because_the_guard_is_deliberately_over_broad(
        self, project, tmp_path
    ):
        assert self.guard('echo "git push origin main" > notes.txt', project, tmp_path).returncode == 2

    def test_the_override_label_the_guard_names_is_the_one_the_workflow_uses(self, guard_module):
        spec = importlib.util.spec_from_file_location("ai_review", REPO / "scripts" / "ai_review.py")
        ai_review = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(ai_review)

        assert guard_module.OVERRIDE_LABEL == ai_review.OVERRIDE_LABEL

    @pytest.mark.parametrize(
        ("tool", "tool_input"),
        [
            ("mcp__github__issue_write", {"method": "update", "labels": ["bug", "ai-review-override"]}),
            ("mcp__github__update_pull_request", {"pullNumber": 5, "labels": ["ai-review-override"]}),
            ("mcp__github__issue_write", {"labels": ["AI-Review-Override"]}),
            ("mcp__plugin_github_github__issue_write", {"labels": ["ai-review-override"]}),
            ("mcp__github__issue_write", {"nested": [{"add_labels": {"x": "AI-review-override"}}]}),
        ],
    )
    def test_a_github_mcp_call_applying_the_override_label_is_denied(self, project, tmp_path, tool, tool_input):
        result = self.run_guard({"tool_name": tool, "tool_input": tool_input})

        assert result.returncode == 2
        assert "ai-review-override label" in result.stderr

    def test_a_github_mcp_call_without_the_override_label_is_allowed(self, project, tmp_path):
        payload = {"tool_name": "mcp__github__issue_write", "tool_input": {"labels": ["bug"], "title": "x"}}

        assert self.run_guard(payload).returncode == 0

    @pytest.mark.parametrize(
        "tool_input",
        [
            {"pullNumber": 5, "body": "Do not add the ai-review-override label yet."},
            {"issue_number": 5, "body": "ai-review-override", "title": "ai-review-override"},
        ],
    )
    def test_a_github_mcp_call_that_only_mentions_the_override_label_is_allowed(self, project, tmp_path, tool_input):
        payload = {"tool_name": "mcp__github__update_pull_request", "tool_input": tool_input}

        assert self.run_guard(payload).returncode == 0

    def test_a_github_merge_tool_under_another_server_prefix_is_denied(self, project, tmp_path):
        payload = {"tool_name": "mcp__plugin_github_github__merge_pull_request", "tool_input": {"pullNumber": 5}}

        assert self.run_guard(payload).returncode == 2

    def test_a_github_tool_that_is_not_a_write_the_owner_reserves_is_allowed(self, project, tmp_path):
        payload = {"tool_name": "mcp__github__create_pull_request", "tool_input": {"title": "x"}}

        assert self.run_guard(payload).returncode == 0

    @pytest.mark.parametrize(
        ("tool", "tool_input", "code"),
        [
            ("mcp__GitHub__merge_pull_request", {"pullNumber": 5}, 2),
            ("mcp__gh__issue_write", {"labels": ["ai-review-override"]}, 2),
            ("mcp__gh__merge_pull_request", {"pullNumber": 5}, 2),
            ("mcp__GH__merge_pull_request", {"pullNumber": 5}, 2),
            ("mcp__exa__web_search_exa", {"query": "ai-review-override"}, 0),
            ("mcp__other__merge_pull_request", {"pullNumber": 5}, 2),
            ("mcp__other__pull_request_review_write", {"method": "create"}, 2),
            ("mcp__x__delete_repository", {"repo": "r"}, 2),
            ("mcp__github__delete_repository", {"repo": "r"}, 2),
            ("mcp__other__create_pull_request", {"title": "x"}, 0),
            ("mcp__other__push_files", {"branch": "x"}, 0),
        ],
    )
    def test_the_guard_decides_by_server_name_inside_not_by_the_matcher(
        self, project, tmp_path, tool, tool_input, code
    ):
        payload = {"tool_name": tool, "tool_input": tool_input}

        assert self.run_guard(payload).returncode == code

    def test_settings_deny_the_github_mcp_write_tools_and_route_them_to_the_guard(self):
        settings = json.loads((REPO / ".claude" / "settings.json").read_text())

        assert {
            "mcp__github__merge_pull_request",
            "mcp__github__pull_request_review_write",
            "mcp__github__push_files",
            "mcp__github__create_or_update_file",
            "mcp__github__delete_file",
        } <= set(settings["permissions"]["deny"])
        entries = [e for e in settings["hooks"]["PreToolUse"] if e["matcher"] == "mcp__.*"]
        assert entries
        assert any("no_merge_guard.py" in h["command"] for e in entries for h in e["hooks"])

    @pytest.mark.parametrize("payload", [{}, {"tool_input": None}, {"tool_input": {"command": 5}}, {"tool_input": {}}])
    def test_a_missing_or_odd_payload_fails_open(self, project, tmp_path, payload):
        assert self.run_guard(payload).returncode == 0

    def test_settings_wire_the_guard_and_leave_merges_and_the_api_to_it(self):
        settings = json.loads((REPO / ".claude" / "settings.json").read_text())

        commands = [h["command"] for entry in settings["hooks"]["PreToolUse"] for h in entry["hooks"]]
        assert any("no_merge_guard.py" in command for command in commands)
        deny = settings["permissions"]["deny"]
        assert "Bash(gh pr review *)" in deny
        assert not [rule for rule in deny if rule.startswith(("Bash(gh pr merge", "Bash(gh api"))]


def test_every_hook_command_quotes_the_project_folder():
    settings = json.loads((REPO / ".claude" / "settings.json").read_text())
    commands = [hook["command"] for groups in settings["hooks"].values() for group in groups for hook in group["hooks"]]

    assert commands
    for command in commands:
        assert command.count("$CLAUDE_PROJECT_DIR") == len(re.findall(r'"\$CLAUDE_PROJECT_DIR[^"]*"', command)), command


SCRIPTS_WITHOUT_TESTS: set[str] = set()


def _stop_gate():
    spec = importlib.util.spec_from_file_location("stop_gate_under_test", HOOKS / "stop_gate.py")
    module = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(HOOKS))
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(HOOKS))
    return module


def test_every_file_the_stop_gate_maps_exists():
    for source, tests in _stop_gate().TOOLING_TESTS.items():
        for name in [source, *tests]:
            assert (REPO / name).is_file(), name


def test_every_script_selects_a_test():
    gate = _stop_gate()

    untested = {
        script.name
        for script in (REPO / "scripts").glob("*.py")
        if not gate.tooling_tests_for(script.relative_to(REPO), REPO)
    }
    assert untested == SCRIPTS_WITHOUT_TESTS


class TestPytestSerialize:
    """A pytest run is refused only while another pytest process works in the same repo."""

    def _hook(self, project: Path, command: str = "pytest tests/test_x.py") -> str:
        env = {**os.environ, "CLAUDE_PROJECT_DIR": str(project), "PYTHONDONTWRITEBYTECODE": "1"}
        done = subprocess.run(
            ["bash", str(HOOKS / "pytest-serialize.sh")],
            input=json.dumps({"tool_name": "Bash", "tool_input": {"command": command}}),
            capture_output=True,
            text=True,
            env=env,
            cwd=project,
            timeout=30,
        )
        assert done.returncode == 0, done.stderr
        return done.stdout

    def _start(self, project: Path, argv: list[str]) -> subprocess.Popen[bytes]:
        return subprocess.Popen(argv, cwd=project)

    def test_a_python_pytest_in_the_repo_blocks(self, project: Path) -> None:
        proc = self._start(project, [sys.executable, "-c", "import time; time.sleep(30)", "pytest"])
        try:
            assert '"deny"' in self._hook(project)
        finally:
            proc.kill()
            proc.wait()

    @pytest.mark.parametrize(
        ("command", "denied"),
        [
            (".venv/bin/pytest tests/x.py", True),
            ("/opt/venv/bin/pytest", True),
            ("bash -lc 'pytest tests/x.py'", True),
            ("pytest; echo done", True),
            ("cd x && python -m pytest", True),
            ("TZ=UTC timeout 60 pytest", True),
            ("grep pytest pyproject.toml", False),
            ("git commit -m 'fix pytest run'", False),
            ("cat pytest.ini", False),
        ],
    )
    def test_only_a_command_that_starts_pytest_is_refused(self, project: Path, command, denied) -> None:
        proc = self._start(project, [sys.executable, "-c", "import time; time.sleep(30)", "pytest"])
        try:
            assert ('"deny"' in self._hook(project, command)) is denied
        finally:
            proc.kill()
            proc.wait()

    def test_a_pytest_in_a_sibling_whose_name_extends_the_repo_does_not_block(
        self, project: Path, tmp_path: Path
    ) -> None:
        sibling = tmp_path / f"{project.name}-2"
        sibling.mkdir()
        proc = self._start(sibling, [sys.executable, "-c", "import time; time.sleep(30)", "pytest"])
        try:
            assert self._hook(project) == ""
        finally:
            proc.kill()
            proc.wait()

    def test_a_non_python_process_naming_pytest_does_not_block(self, project: Path) -> None:
        # The Claude CLI on GitHub carries `--allowedTools "Bash(pytest *)"` in its argv; it is not a test run.
        # `; :` stops bash from exec'ing into sleep, which would drop that argv.
        proc = self._start(project, ["bash", "-c", "sleep 30; :", "claude", "--allowedTools", "Bash(pytest *)"])
        try:
            assert self._hook(project) == ""
        finally:
            proc.kill()
            proc.wait()

    def test_a_pytest_in_another_repo_does_not_block(self, project: Path, tmp_path: Path) -> None:
        other = tmp_path / "other"
        other.mkdir()
        proc = self._start(other, [sys.executable, "-c", "import time; time.sleep(30)", "pytest"])
        try:
            assert self._hook(project) == ""
        finally:
            proc.kill()
            proc.wait()
