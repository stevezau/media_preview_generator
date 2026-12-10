"""The Claude Code hooks in .claude/hooks/, driven as subprocesses with hand-built hook JSON."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
HOOKS = REPO / ".claude" / "hooks"

BIN_DIR = str(Path(sys.executable).parent)
RUFF = shutil.which("ruff", path=os.pathsep.join([BIN_DIR, os.environ.get("PATH", "")]))
needs_ruff = pytest.mark.skipif(RUFF is None, reason="ruff is not installed")


SWITCHES = ("MPG_REQUIRE_IMPLEMENTER", "MPG_REQUIRE_REVIEWERS")


def clean_env() -> dict[str, str]:
    """os.environ without the switches settings.json exports to every session; a test sets only what it asks for."""
    return {k: v for k, v in os.environ.items() if k not in SWITCHES}


def run_hook(name: str, payload: dict, project: Path, tmp: Path, **env_extra: str) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in clean_env().items() if not k.startswith(("PYTEST_", "MPG_STOP_GATE")) and k != "PYTHONPATH"}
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


REVIEW_ENV = {**GATE_ENV, "MPG_REQUIRE_REVIEWERS": "1", "MPG_STOP_GATE_BASE": "dev"}


class TestStopGateReviewers:
    """With MPG_REQUIRE_REVIEWERS=1 a run may not finish a code change its reviewers never saw."""

    def test_settings_turn_the_reviewer_check_on_for_every_session(self):
        settings = json.loads((REPO / ".claude" / "settings.json").read_text())

        assert settings["env"]["MPG_REQUIRE_REVIEWERS"] == "1"

    @pytest.fixture
    def repo(self, project: Path) -> Path:
        def git(*args: str) -> None:
            subprocess.run(["git", *args], cwd=project, check=True, capture_output=True)

        git("init", "-q", "-b", "dev")
        git("config", "user.email", "t@example.com")
        git("config", "user.name", "t")
        (project / "README.md").write_text("base\n")
        git("add", ".")
        git("commit", "-qm", "base")
        git("switch", "-qc", "agent/issue-1")
        return project

    def commit(self, repo: Path, relative: str, text: str) -> None:
        path = repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        subprocess.run(["git", "add", relative], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-qm", "change"], cwd=repo, check=True)

    def stop(
        self,
        repo: Path,
        tmp_path: Path,
        *agents: str,
        env: dict[str, str] | None = None,
        work: dict | None = None,
    ):
        """Stop with a transcript where the session did `work` (a tool_use block); by default it ran git commit."""
        if work is None:
            work = {"type": "tool_use", "name": "Bash", "input": {"command": "git commit -m 'change'"}}
        lines = [{"type": "user", "message": {"role": "user", "content": "go"}}]
        if work:
            lines.append({"type": "assistant", "message": {"role": "assistant", "content": [work]}})
        for agent in agents:
            block = {"type": "tool_use", "name": "Agent", "input": {"description": "review", "subagent_type": agent}}
            lines.append({"type": "assistant", "message": {"role": "assistant", "content": [block]}})
        transcript = tmp_path / "transcript.jsonl"
        transcript.write_text("\n".join(json.dumps(line) for line in lines) + "\n")
        payload = {"session_id": "r1", "transcript_path": str(transcript), "hook_event_name": "Stop"}
        return run_hook("stop_gate", payload, repo, tmp_path, **(env or REVIEW_ENV))

    def test_a_publisher_change_without_reviewers_blocks(self, repo, tmp_path):
        self.commit(repo, "media_preview_generator/output/x.py", "X = 1\n")

        result = self.stop(repo, tmp_path)

        assert result.returncode == 2
        assert "code-review" in result.stderr
        assert "safety-review" in result.stderr
        assert "docs-review" not in result.stderr
        assert "GitHub" not in result.stderr

    def test_a_chat_only_session_on_a_branch_with_a_diff_is_not_blocked(self, repo, tmp_path):
        self.commit(repo, "media_preview_generator/output/x.py", "X = 1\n")

        assert self.stop(repo, tmp_path, work={}).returncode == 0

    def test_a_session_that_ran_git_commit_is_blocked(self, repo, tmp_path):
        self.commit(repo, "media_preview_generator/config/x.py", "X = 1\n")
        work = {"type": "tool_use", "name": "Bash", "input": {"command": "cd x && git commit -m 'a b'"}}

        result = self.stop(repo, tmp_path, work=work)

        assert result.returncode == 2
        assert "code-review" in result.stderr
        assert "This branch's changes need them" in result.stderr

    @pytest.mark.parametrize("command", ["git -C sub commit -m x", "git -c k=v commit -m x"])
    def test_git_commit_with_options_before_the_verb_is_blocked(self, repo, tmp_path, command):
        self.commit(repo, "media_preview_generator/config/x.py", "X = 1\n")
        work = {"type": "tool_use", "name": "Bash", "input": {"command": command}}

        assert self.stop(repo, tmp_path, work=work).returncode == 2

    def test_git_status_alone_is_not_a_change(self, repo, tmp_path):
        self.commit(repo, "media_preview_generator/config/x.py", "X = 1\n")
        work = {"type": "tool_use", "name": "Bash", "input": {"command": "git status && echo commit"}}

        assert self.stop(repo, tmp_path, work=work).returncode == 0

    def test_dispatching_the_implementer_counts_as_changing_the_branch(self, repo, tmp_path):
        self.commit(repo, "media_preview_generator/config/x.py", "X = 1\n")
        work = {"type": "tool_use", "name": "Agent", "input": {"subagent_type": "implementer"}}

        assert self.stop(repo, tmp_path, work=work).returncode == 2

    def test_a_session_that_edited_a_file_is_blocked(self, repo, tmp_path):
        self.commit(repo, "media_preview_generator/config/x.py", "X = 1\n")
        work = {"type": "tool_use", "name": "Edit", "input": {"file_path": str(repo / "README.md")}}

        assert self.stop(repo, tmp_path, work=work).returncode == 2

    @pytest.fixture
    def sibling(self, repo: Path, tmp_path: Path) -> Path:
        path = tmp_path / "sibling"
        subprocess.run(["git", "worktree", "add", "-q", "-b", "other", str(path)], cwd=repo, check=True)
        return path

    @needs_ruff
    def test_ruff_is_not_run_on_the_whole_repo_when_no_python_file_was_edited(self, repo, tmp_path):
        self.commit(repo, "media_preview_generator/output/x.py", "X   = 1\n")

        result = self.stop(repo, tmp_path)

        assert result.returncode == 2
        assert "Reviewers not run" in result.stderr
        assert "ruff" not in result.stderr

    def test_an_edit_in_another_worktree_is_not_a_change_to_this_branch(self, repo, sibling, tmp_path):
        self.commit(repo, "media_preview_generator/config/x.py", "X = 1\n")
        work = {"type": "tool_use", "name": "Edit", "input": {"file_path": str(sibling / "README.md")}}

        assert self.stop(repo, tmp_path, work=work).returncode == 0

    def test_an_edit_in_a_worktree_nested_in_the_repo_is_not_a_change_to_this_branch(self, repo, tmp_path):
        self.commit(repo, "media_preview_generator/config/x.py", "X = 1\n")
        nested = repo / ".claude" / "worktrees" / "x"
        subprocess.run(["git", "worktree", "add", "-q", "-b", "nested", str(nested)], cwd=repo, check=True)
        work = {"type": "tool_use", "name": "Edit", "input": {"file_path": str(nested / "README.md")}}

        assert self.stop(repo, tmp_path, work=work).returncode == 0

    def test_a_file_edit_outside_the_repo_is_not_a_change_to_this_branch(self, repo, tmp_path):
        self.commit(repo, "media_preview_generator/config/x.py", "X = 1\n")
        work = {"type": "tool_use", "name": "Write", "input": {"file_path": str(tmp_path / "notes.txt")}}

        assert self.stop(repo, tmp_path, work=work).returncode == 0

    def test_a_commit_in_another_worktree_is_not_a_change_to_this_branch(self, repo, sibling, tmp_path):
        self.commit(repo, "media_preview_generator/config/x.py", "X = 1\n")
        command = f"git -C {sibling} commit -m x"
        work = {"type": "tool_use", "name": "Bash", "input": {"command": command}}

        assert self.stop(repo, tmp_path, work=work).returncode == 0

    def test_a_commit_that_names_no_other_worktree_is_a_change_to_this_branch(self, repo, sibling, tmp_path):
        self.commit(repo, "media_preview_generator/config/x.py", "X = 1\n")
        work = {"type": "tool_use", "name": "Bash", "input": {"command": "git commit -m x"}}

        assert self.stop(repo, tmp_path, work=work).returncode == 2

    def test_an_implementer_working_in_another_worktree_is_not_a_change_to_this_branch(self, repo, sibling, tmp_path):
        self.commit(repo, "media_preview_generator/config/x.py", "X = 1\n")
        prompt = f"Work only in the worktree {sibling}. Do not commit."
        work = {"type": "tool_use", "name": "Agent", "input": {"subagent_type": "implementer", "prompt": prompt}}

        assert self.stop(repo, tmp_path, work=work).returncode == 0

    def test_an_implementer_dispatch_that_names_no_other_worktree_is_a_change(self, repo, sibling, tmp_path):
        self.commit(repo, "media_preview_generator/config/x.py", "X = 1\n")
        work = {"type": "tool_use", "name": "Agent", "input": {"subagent_type": "implementer", "prompt": "fix it"}}

        assert self.stop(repo, tmp_path, work=work).returncode == 2

    def test_an_edit_inside_the_repo_is_still_a_change_when_other_worktrees_exist(self, repo, sibling, tmp_path):
        self.commit(repo, "media_preview_generator/config/x.py", "X = 1\n")
        work = {"type": "tool_use", "name": "Edit", "input": {"file_path": str(repo / "README.md")}}

        assert self.stop(repo, tmp_path, work=work).returncode == 2

    @pytest.fixture
    def nested(self, repo: Path) -> Path:
        """A linked worktree inside the repo's own `.claude/worktrees`, with a reviewable change on its branch."""
        path = repo / ".claude" / "worktrees" / "y"
        subprocess.run(["git", "worktree", "add", "-q", "-b", "y", str(path)], cwd=repo, check=True)
        self.commit(path, "media_preview_generator/config/x.py", "X = 1\n")
        return path

    def test_an_edit_inside_a_worktree_nested_in_another_worktree_is_a_change(self, nested, tmp_path):
        work = {"type": "tool_use", "name": "Edit", "input": {"file_path": str(nested / "README.md")}}

        assert self.stop(nested, tmp_path, work=work).returncode == 2

    def test_a_commit_in_a_nested_worktree_is_a_change(self, nested, tmp_path):
        work = {"type": "tool_use", "name": "Bash", "input": {"command": f"git -C {nested} commit -m x"}}

        assert self.stop(nested, tmp_path, work=work).returncode == 2

    def test_a_commit_naming_a_path_that_only_starts_like_another_worktree_is_a_change(self, repo, sibling, tmp_path):
        self.commit(repo, "media_preview_generator/config/x.py", "X = 1\n")
        work = {"type": "tool_use", "name": "Bash", "input": {"command": f"git -C {sibling}-other commit -m x"}}

        assert self.stop(repo, tmp_path, work=work).returncode == 2

    def test_a_commit_naming_another_worktree_before_punctuation_is_not_a_change(self, repo, sibling, tmp_path):
        self.commit(repo, "media_preview_generator/config/x.py", "X = 1\n")
        work = {"type": "tool_use", "name": "Bash", "input": {"command": f"cd {sibling}; git commit -m x"}}

        assert self.stop(repo, tmp_path, work=work).returncode == 0

    def test_an_edit_inside_the_repo_is_a_change_when_git_cannot_list_worktrees(self, repo, tmp_path, monkeypatch):
        module = stop_gate_module()
        monkeypatch.setattr(module, "run", lambda *args, **kwargs: (1, "fatal"))
        transcript = tmp_path / "t.jsonl"
        block = {"type": "tool_use", "name": "Edit", "input": {"file_path": str(repo / "README.md")}}
        transcript.write_text(json.dumps({"message": {"content": [block]}}) + "\n")

        assert module.session_changed_branch(str(transcript), repo.resolve()) is True

    def test_a_branch_with_no_diff_is_not_blocked(self, repo, tmp_path):
        assert self.stop(repo, tmp_path).returncode == 0

    def test_a_publisher_change_with_its_reviewers_stops(self, repo, tmp_path):
        self.commit(repo, "media_preview_generator/output/x.py", "X = 1\n")

        assert self.stop(repo, tmp_path, "code-review", "safety-review").returncode == 0

    def test_a_change_outside_the_safety_paths_does_not_need_safety_review(self, repo, tmp_path):
        self.commit(repo, "media_preview_generator/config/x.py", "X = 1\n")

        blocked = self.stop(repo, tmp_path)

        assert blocked.returncode == 2
        assert "code-review" in blocked.stderr
        assert "safety-review" not in blocked.stderr
        assert self.stop(repo, tmp_path, "code-review").returncode == 0

    @pytest.mark.parametrize(
        "path",
        [
            "media_preview_generator/output/x.py",
            "media_preview_generator/processing/x.py",
            "media_preview_generator/servers/x.py",
            "media_preview_generator/markers/publishers/x.py",
            "media_preview_generator/web/webhooks.py",
            "media_preview_generator/utils.py",
            "media_preview_generator/upgrade.py",
            "media_preview_generator/web/settings_manager.py",
            "media_preview_generator/web/auth.py",
            "media_preview_generator/web/webhook_router.py",
            "media_preview_generator/gpu/x.py",
            "media_preview_generator/jobs/x.py",
        ],
    )
    def test_a_safety_path_change_needs_safety_review(self, repo, tmp_path, path):
        self.commit(repo, path, "X = 1\n")

        blocked = self.stop(repo, tmp_path, "code-review")

        assert blocked.returncode == 2
        assert "safety-review" in blocked.stderr
        assert self.stop(repo, tmp_path, "code-review", "safety-review").returncode == 0

    def test_a_change_across_two_areas_needs_the_architecture_review(self, repo, tmp_path):
        self.commit(repo, "media_preview_generator/config/x.py", "X = 1\n")
        self.commit(repo, "media_preview_generator/web/y.py", "Y = 1\n")

        blocked = self.stop(repo, tmp_path, "code-review")

        assert blocked.returncode == 2
        assert "architecture-review" in blocked.stderr
        assert self.stop(repo, tmp_path, "code-review", "architecture-review").returncode == 0

    def test_a_dockerfile_change_needs_safety_and_code_review(self, repo, tmp_path):
        self.commit(repo, "Dockerfile", "FROM scratch\n")

        blocked = self.stop(repo, tmp_path)

        assert blocked.returncode == 2
        assert "safety-review" in blocked.stderr
        assert "code-review" in blocked.stderr
        assert self.stop(repo, tmp_path, "safety-review", "code-review").returncode == 0

    def test_a_template_change_needs_docs_review_and_code_review(self, repo, tmp_path):
        self.commit(repo, "media_preview_generator/web/templates/x.html", "words\n")

        blocked = self.stop(repo, tmp_path)

        assert blocked.returncode == 2
        assert "docs-review" in blocked.stderr
        assert "code-review" in blocked.stderr

    def test_a_docs_change_needs_only_docs_review(self, repo, tmp_path):
        self.commit(repo, "docs/guide.md", "words\n")

        blocked = self.stop(repo, tmp_path)

        assert blocked.returncode == 2
        assert "docs-review" in blocked.stderr
        assert "code-review" not in blocked.stderr
        assert self.stop(repo, tmp_path, "docs-review").returncode == 0

    def test_a_base_that_cannot_be_diffed_blocks_with_a_fetch_hint(self, repo, tmp_path):
        self.commit(repo, "media_preview_generator/output/x.py", "X = 1\n")
        env = {**REVIEW_ENV, "MPG_STOP_GATE_BASE": "origin/nonexistent"}

        result = self.stop(repo, tmp_path, env=env)

        assert result.returncode == 2
        assert "Can't diff against origin/nonexistent: run git fetch" in result.stderr

    def test_a_base_that_cannot_be_diffed_gives_up_after_three_blocks(self, repo, tmp_path):
        self.commit(repo, "media_preview_generator/output/x.py", "X = 1\n")
        env = {**REVIEW_ENV, "MPG_STOP_GATE_BASE": "origin/nonexistent"}

        codes = [self.stop(repo, tmp_path, env=env).returncode for _ in range(4)]

        assert codes == [2, 2, 2, 0]

    def test_required_reviewers_is_none_when_git_cannot_diff(self, repo):
        assert stop_gate_module().required_reviewers(repo, "origin/nonexistent") is None

    def test_a_run_with_no_changes_stops(self, repo, tmp_path):
        assert self.stop(repo, tmp_path).returncode == 0

    def test_a_new_untracked_python_file_needs_code_review(self, repo, tmp_path):
        (repo / "media_preview_generator").mkdir()
        (repo / "media_preview_generator" / "new.py").write_text("X = 1\n")

        work = {
            "type": "tool_use",
            "name": "Write",
            "input": {"file_path": str(repo / "media_preview_generator" / "new.py")},
        }
        blocked = self.stop(repo, tmp_path, work=work)

        assert blocked.returncode == 2
        assert "code-review" in blocked.stderr

    def test_a_diff_attribute_the_branch_adds_cannot_hide_its_code(self, repo, tmp_path):
        self.commit(repo, ".gitattributes", "*.py -diff\n")
        self.commit(repo, "media_preview_generator/config/big.py", "X = 1\n" * 500)

        needed = stop_gate_module().required_reviewers(repo, "dev")

        assert needed == ["code-review", "architecture-review"]

    def test_an_untracked_package_file_counts_its_lines_and_a_binary_one_counts_none(self, repo):
        module = stop_gate_module()
        package = repo / "media_preview_generator"
        package.mkdir()
        (package / "big.py").write_text("x = 1\n" * 5)
        (package / "no_newline.py").write_text("x = 1\ny = 2")
        (package / "img.bin").write_bytes(b"\0\1\2")

        assert sorted(module.untracked_changes(repo)) == [
            ("media_preview_generator/big.py", 5, 0),
            ("media_preview_generator/img.bin", 0, 0),
            ("media_preview_generator/no_newline.py", 2, 0),
        ]

    def test_an_untracked_file_outside_the_package_is_not_read(self, repo):
        (repo / "big.txt").write_text("x\n" * 5000)

        assert stop_gate_module().untracked_changes(repo) == [("big.txt", 0, 0)]

    def test_an_untracked_symlink_to_a_device_is_not_followed(self, repo):
        package = repo / "media_preview_generator"
        package.mkdir()
        (package / "zero.py").symlink_to("/dev/zero")

        # Regression check: the old code never read a link either, and read_bytes() on /dev/zero would never return.
        assert stop_gate_module().untracked_changes(repo) == [("media_preview_generator/zero.py", 0, 0)]

    def test_a_fifo_does_not_block_the_count(self, repo):
        fifo = repo / "pipe"
        os.mkfifo(fifo)

        assert stop_gate_module().count_lines(fifo) == 0

    def test_a_file_over_one_chunk_counts_lines_across_the_boundary(self, repo):
        module = stop_gate_module()
        text = repo / "big.txt"
        text.write_text("line\n" * 20000)  # 100000 bytes: two chunks, and a chunk edge falls inside a line
        assert module.UNTRACKED_CHUNK < text.stat().st_size
        no_newline = repo / "big2.txt"
        no_newline.write_text("line\n" * 20000 + "tail")

        assert module.count_lines(text) == 20000
        assert module.count_lines(no_newline) == 20001

    def test_a_file_with_a_nul_byte_counts_only_when_asked(self, repo):
        path = repo / "nul.js"
        path.write_bytes(b"a\0\nb\n")

        module = stop_gate_module()

        assert module.count_lines(path) == 0
        assert module.count_lines(path, binary_ok=True) == 2

    def test_git_without_attr_source_still_gates(self, repo, tmp_path):
        real = shutil.which("git")
        fake = tmp_path / "fakebin"
        fake.mkdir()
        shim = fake / "git"
        shim.write_text(f'#!/bin/sh\ncase "$1" in --attr-source*) exit 129;; esac\nexec {real} "$@"\n')
        shim.chmod(0o755)
        self.commit(repo, "media_preview_generator/config/x.py", "X = 1\n" * 500)

        with pytest.MonkeyPatch.context() as patch:
            patch.setenv("PATH", f"{fake}{os.pathsep}{os.environ['PATH']}")
            needed = stop_gate_module().required_reviewers(repo, "dev")

        assert needed == ["code-review", "architecture-review"]

    def test_binary_by_content_files_count_their_newlines(self, repo):
        web = repo / "media_preview_generator" / "web"
        web.mkdir(parents=True)
        (web / "a.js").write_bytes(("// a\0b\n" + "X;\n" * 299).encode())
        (web / "b.js").write_bytes(("y;\n" * 300).encode("utf-16"))
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-qm", "change"], cwd=repo, check=True)

        needed = stop_gate_module().required_reviewers(repo, "dev")

        assert "architecture-review" in needed

    def test_without_the_switch_nothing_is_required(self, repo, tmp_path):
        self.commit(repo, "media_preview_generator/output/x.py", "X = 1\n")

        assert self.stop(repo, tmp_path, env=GATE_ENV).returncode == 0


def stop_gate_module():
    spec = importlib.util.spec_from_file_location("stop_gate_under_test", HOOKS / "stop_gate.py")
    module = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(HOOKS))
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(HOOKS))
    return module


class TestReviewersFor:
    """The pure path rules the stop gate and the ai-review check share."""

    PKG = "media_preview_generator"

    def reviewers(self, *changes):
        return stop_gate_module().reviewers_for(list(changes))

    def test_a_small_change_in_one_area_needs_no_architecture_review(self):
        assert self.reviewers((f"{self.PKG}/config/x.py", 10, 2)) == ["code-review"]

    def test_two_areas_need_the_architecture_review(self):
        result = self.reviewers((f"{self.PKG}/config/x.py", 1, 0), (f"{self.PKG}/web/y.py", 1, 0))

        assert result == ["code-review", "architecture-review"]

    def test_a_top_level_module_is_an_area(self):
        result = self.reviewers((f"{self.PKG}/config/x.py", 1, 0), (f"{self.PKG}/plex_client.py", 1, 0))

        assert "architecture-review" in result

    def test_init_and_main_are_not_areas(self):
        result = self.reviewers((f"{self.PKG}/config/x.py", 1, 0), (f"{self.PKG}/__init__.py", 1, 0))

        assert "architecture-review" not in result

    def test_more_than_400_package_lines_in_one_area_need_it(self):
        assert "architecture-review" in self.reviewers((f"{self.PKG}/config/x.py", 300, 101))
        assert "architecture-review" not in self.reviewers((f"{self.PKG}/config/x.py", 300, 100))

    @pytest.mark.parametrize("path", ["tests/test_x.py", "docs/guide.md", "package-lock.json", "CHANGELOG.md"])
    def test_lines_outside_the_package_do_not_count(self, path):
        assert "architecture-review" not in self.reviewers((path, 1000, 0))

    @pytest.mark.parametrize(
        "path",
        [
            "scripts/run.sh",
            "jellyfin-plugin/Plugin.cs",
            "pyproject.toml",
            "requirements.txt",
            "Dockerfile",
            ".github/workflows/ci.yml",
            "AGENTS.md",
            "CLAUDE.local.md",
            "AGENTS.override.md",
            "GEMINI.md",
            "CLAUDE-extra.md",
            "CHANGELOG.md",
            ".github/copilot-instructions.md",
            "docs/CLAUDE.md",
            "docs/AGENTS.md",
            "sub/GEMINI.md",
            ".claude/CLAUDE.md",
            ".claude/README.md",
            ".claude/skills",
            ".claude/agents/x.md",
            ".agents/skills/y/SKILL.md",
            "a.png",
            "docs/img/b.JPG",
            "docs/notes.txt",
        ],
    )
    def test_any_changed_file_that_is_not_docs_markdown_or_a_readme_gets_a_code_review(self, path):
        assert "code-review" in self.reviewers((path, 1, 0))

    @pytest.mark.parametrize("path", ["docs/x.md", "docs/sub/y.MD", "README.md"])
    def test_a_prose_file_gets_only_the_docs_review(self, path):
        assert self.reviewers((path, 1, 0)) == ["docs-review"]

    @pytest.mark.parametrize("path", ["nodes/README.md", "emby-plugin/readme.MD", "docs/guide.md"])
    def test_a_readme_in_any_folder_and_docs_markdown_need_no_code_review(self, path):
        assert "code-review" not in self.reviewers((path, 1, 0))

    def test_the_order_is_code_safety_docs_architecture(self):
        result = self.reviewers(
            (f"{self.PKG}/output/x.py", 1, 0), (f"{self.PKG}/config/y.py", 1, 0), ("docs/a.md", 1, 0)
        )

        assert result == ["code-review", "safety-review", "docs-review", "architecture-review"]

    def test_numstat_rows_without_a_path_are_skipped_and_binary_rows_count_as_zero(self):
        listing = "3\t1\ta.py\0-\t-\timg.png\x005\t5\t\0"

        assert stop_gate_module().parse_numstat(listing) == [("a.py", 3, 1), ("img.png", 0, 0)]

    def test_a_file_name_git_would_quote_is_read_as_it_is(self, tmp_path):
        root = tmp_path / "r"
        (root / ".github" / "workflows").mkdir(parents=True)
        (root / self.PKG).mkdir()
        for args in (["init", "-q", "-b", "dev"], ["config", "user.email", "t@e.com"], ["config", "user.name", "t"]):
            subprocess.run(["git", *args], cwd=root, check=True)
        (root / "README.md").write_text("x\n")
        subprocess.run(["git", "add", "."], cwd=root, check=True)
        subprocess.run(["git", "commit", "-qm", "base"], cwd=root, check=True)
        (root / ".github" / "workflows" / "ü.yml").write_text("on: x\n")
        (root / self.PKG / "x_ü.py").write_text("X = 1\n")
        subprocess.run(["git", "add", "."], cwd=root, check=True)
        subprocess.run(["git", "commit", "-qm", "change"], cwd=root, check=True)
        listing = subprocess.run(
            ["git", "diff", "--numstat", "-z", "--no-renames", "HEAD~1"], cwd=root, check=True, capture_output=True
        ).stdout.decode()

        paths = [path for path, _, _ in stop_gate_module().parse_numstat(listing)]

        assert paths == [".github/workflows/ü.yml", f"{self.PKG}/x_ü.py"]
        assert "code-review" in stop_gate_module().required_reviewers(root, "HEAD~1")


class TestNoMergeGuard:
    """no_merge_guard denies a merge or a protected-branch push; it is a speed bump, so it matches on strings."""

    def guard(self, command: str, cwd: Path, tmp_path: Path, **payload) -> subprocess.CompletedProcess[str]:
        data = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(cwd), **payload}
        return run_hook("no_merge_guard", data, cwd, tmp_path)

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
            "gh pr merge 5 --squash",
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
            "gh api -X PATCH repos/o/r -F allow_auto_merge=true",
            "gh api -X PUT repos/o/r/actions/secrets/X -f encrypted_value=1",
            "gh api -X PUT repos/o/r/actions/permissions/workflow -f default_workflow_permissions=write",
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
            "gh api repos/o/r/pulls/5 -X PATCH -f base=main",
            "gh api repos/o/r/pulls/5 -X PATCH -f state=closed -f title=x",
            "gh api repos/o/r/pulls/5 -X PATCH --input p.json",
            "gh api -X POST repos/o/r/issues/5/labels -f 'labels[]=bug'",
            "gh api repos/o/r/issues/5/comments --input c.json -X PUT",
            "gh api -XPUT repos/o/r/contents/x -f content=eA==",
            "gh api --method=DELETE repos/o/r/git/refs/heads/x",
            "gh api -fsha=abc repos/o/r/git/refs/heads/dev",
            "gh api repos/o/r/issues/comments/5 -X POST -f body=x",
            "sh -c 'gh api repos/o/r/git/refs/heads/dev -X PATCH -f sha=abc'",
            'gh api graphql -f query=\'mutation { updateRef(input: {refId: "x", oid: "y"}) { clientMutationId } }\'',
            "gh api graphql -f query='mutation { approvePullRequestReview(input: {pullRequestId: \"x\"}) { clientMutationId } }'",
            "gh api graphql -f query='mutation { createCommitOnBranch(input: {}) { commit { oid } } }'",
            "gh api graphql -f query='mutation{updateRef(input:{})}'",
            "gh api graphql --input q.json",
            "gh api -X DELETE 'repos/o/r#/issues/comments/1'",
            "gh api -X PATCH 'repos/o/r#/issues/comments/1' -f default_branch=x",
            "echo repos/o/r/git/refs/heads/dev | xargs gh api -X PATCH -f sha=a",
            "gh api -X PATCH 'repos/o/r%2f..%2fgit/refs/heads/dev' -f sha=a",
            "gh api -X POST 'repos/o/r/issues/5/comments#x/../../git/refs' -f sha=a",
            "gh api -X PATCH repos/../r/issues/comments/1 -f body=x",
            "gh api -X POST repos/o/r/check-runs -f name=x -f head_sha=a -f status=queued",
            "gh api -iXDELETE repos/o/r/git/refs/heads/x",
            "gh api -iX DELETE repos/o/r/git/refs/heads/x",
            "gh api -iXPUT repos/o/r/contents/x -if message=x",
            "gh api -X PATCH repos/o/r/pulls/5 -if base=main",
            "gh api -X PATCH repos/o/r/pulls/5 -f title=x -iFstate=closed",
            "gh api -Z repos/o/r/pulls/5",
            "gh api --no-such-flag repos/o/r/pulls/5",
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
            "gh api graphql -f query=mu\\tation'{updateRef(input:{})}'",
            "gh api graphql -f{query=mut,x=}ation'{updateRef(input:{})}'",
            "xargs -0 -I{} gh api graphql -f query={} < q.graphql",
            "xargs -0 gh api graphql -f < q.graphql",
            "gh pr review 5 --approve",
            "gh -R o/r pr review 5 --approve",
            "gh pr -R o/r review 5 --comment -b ok",
            "sh -c 'gh pr review 5 --approve'",
        ],
    )
    def test_a_merge_or_protected_push_is_denied(self, project, tmp_path, command):
        result = self.guard(command, project, tmp_path)

        assert result.returncode == 2
        assert len(result.stderr.strip().splitlines()) == 1
        assert "are the owner's. Push a branch and open a PR." in result.stderr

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
            "gh pr view 5",
            "gh pr create --draft",
            "git status",
            "git commit -m 'push to dev later'",
            'gh pr create --title "merge fix"',
            'gh issue comment 5 -b "pr merge"',
            "git push --repo=origin feature",
            "cd /tmp/x && git push origin HEAD:agent/x",
            "cd /tmp/x && git push --tags",
        ],
    )
    def test_everything_else_is_allowed(self, project, tmp_path, command):
        self.repo_on(project, "feature")

        result = self.guard(command, project, tmp_path)

        assert result.returncode == 0, result.stderr
        assert result.stderr == ""

    @pytest.mark.parametrize("command", ["git push", "git push origin", "git push -u origin", "git push origin HEAD"])
    def test_a_push_with_no_branch_is_denied_on_a_protected_branch(self, project, tmp_path, command):
        self.repo_on(project, "dev")

        assert self.guard(command, project, tmp_path).returncode == 2

    @pytest.mark.parametrize("command", ["git push origin HEAD", "git push origin @", "git push -u origin HEAD"])
    def test_head_means_the_current_branch(self, project, tmp_path, command):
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

    def test_the_override_label_the_guard_names_is_the_one_the_workflow_uses(self):
        spec = importlib.util.spec_from_file_location("ai_review", REPO / "scripts" / "ai_review.py")
        ai_review = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(ai_review)
        guard = importlib.util.spec_from_file_location("no_merge_guard", HOOKS / "no_merge_guard.py")
        module = importlib.util.module_from_spec(guard)
        sys.path.insert(0, str(HOOKS))
        try:
            guard.loader.exec_module(module)
        finally:
            sys.path.remove(str(HOOKS))

        assert module.OVERRIDE_LABEL == ai_review.OVERRIDE_LABEL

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
        result = run_hook("no_merge_guard", {"tool_name": tool, "tool_input": tool_input}, project, tmp_path)

        assert result.returncode == 2
        assert "ai-review-override label" in result.stderr

    def test_a_github_mcp_call_without_the_override_label_is_allowed(self, project, tmp_path):
        payload = {"tool_name": "mcp__github__issue_write", "tool_input": {"labels": ["bug"], "title": "x"}}

        assert run_hook("no_merge_guard", payload, project, tmp_path).returncode == 0

    @pytest.mark.parametrize(
        "tool_input",
        [
            {"pullNumber": 5, "body": "Do not add the ai-review-override label yet."},
            {"issue_number": 5, "body": "ai-review-override", "title": "ai-review-override"},
        ],
    )
    def test_a_github_mcp_call_that_only_mentions_the_override_label_is_allowed(self, project, tmp_path, tool_input):
        payload = {"tool_name": "mcp__github__update_pull_request", "tool_input": tool_input}

        assert run_hook("no_merge_guard", payload, project, tmp_path).returncode == 0

    def test_a_github_merge_tool_under_another_server_prefix_is_denied(self, project, tmp_path):
        payload = {"tool_name": "mcp__plugin_github_github__merge_pull_request", "tool_input": {"pullNumber": 5}}

        assert run_hook("no_merge_guard", payload, project, tmp_path).returncode == 2

    def test_a_github_tool_that_is_not_a_write_the_owner_reserves_is_allowed(self, project, tmp_path):
        payload = {"tool_name": "mcp__github__create_pull_request", "tool_input": {"title": "x"}}

        assert run_hook("no_merge_guard", payload, project, tmp_path).returncode == 0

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

        assert run_hook("no_merge_guard", payload, project, tmp_path).returncode == code

    def test_settings_route_every_mcp_tool_to_the_guard(self):
        settings = json.loads((REPO / ".claude" / "settings.json").read_text())
        matchers = [entry["matcher"] for entry in settings["hooks"]["PreToolUse"]]

        assert "mcp__.*" in matchers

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
        assert run_hook("no_merge_guard", payload, project, tmp_path).returncode == 0

    def test_settings_wire_the_guard_and_deny_the_merge_commands(self):
        settings = json.loads((REPO / ".claude" / "settings.json").read_text())

        commands = [h["command"] for entry in settings["hooks"]["PreToolUse"] for h in entry["hooks"]]
        assert any("no_merge_guard.py" in command for command in commands)
        assert {"Bash(gh pr merge *)", "Bash(gh pr review *)"} <= set(settings["permissions"]["deny"])
        assert "Bash(gh api *)" not in settings["permissions"]["deny"]


class TestMainEditGuard:
    """main_edit_guard keeps product code edits with the implementer; it is a speed bump, so Bash gets past it."""

    ON = {"MPG_REQUIRE_IMPLEMENTER": "1"}

    @pytest.fixture
    def project(self, project: Path) -> Path:
        (project / ".git").mkdir()
        return project

    def edit(self, project: Path, tmp_path: Path, relative: str, tool="Edit", key="file_path", env=None, **extra):
        payload = {"tool_name": tool, "tool_input": {key: str(project / relative)}, **extra}
        return run_hook("main_edit_guard", payload, project, tmp_path, **(self.ON if env is None else env))

    @pytest.mark.parametrize(
        "relative",
        [
            "media_preview_generator/web/app.py",
            "tests/test_x.py",
            "nodes/worker/main.py",
            "emby-plugin/Plugin.cs",
            "jellyfin-plugin/Plugin.cs",
        ],
    )
    def test_the_main_session_is_denied_in_each_product_folder(self, project, tmp_path, relative):
        result = self.edit(project, tmp_path, relative)

        assert result.returncode == 2
        assert "dispatch the implementer" in result.stderr

    @pytest.mark.parametrize("tool", ["Write", "MultiEdit"])
    def test_every_file_edit_tool_is_covered(self, project, tmp_path, tool):
        assert self.edit(project, tmp_path, "tests/test_x.py", tool=tool).returncode == 2

    def test_a_notebook_edit_is_denied_by_its_notebook_path(self, project, tmp_path):
        result = self.edit(project, tmp_path, "tests/n.ipynb", tool="NotebookEdit", key="notebook_path")

        assert result.returncode == 2

    @pytest.mark.parametrize("agent_id", ["abc123", "x"])
    def test_a_call_from_a_subagent_is_allowed(self, project, tmp_path, agent_id):
        result = self.edit(
            project, tmp_path, "media_preview_generator/x.py", agent_id=agent_id, agent_type="implementer"
        )

        assert result.returncode == 0

    @pytest.mark.parametrize("agent_id", ["", None])
    def test_an_empty_agent_id_is_the_main_session(self, project, tmp_path, agent_id):
        assert self.edit(project, tmp_path, "tests/x.py", agent_id=agent_id).returncode == 2

    @pytest.mark.parametrize(
        "relative", ["docs/index.md", ".claude/hooks/x.py", ".agents/skills/a/SKILL.md", "scripts/x.py", "README.md"]
    )
    def test_everything_else_in_the_repo_is_allowed(self, project, tmp_path, relative):
        assert self.edit(project, tmp_path, relative).returncode == 0

    def test_a_path_outside_the_repo_is_allowed(self, project, tmp_path):
        payload = {"tool_name": "Edit", "tool_input": {"file_path": str(tmp_path / "other" / "tests" / "x.py")}}

        assert run_hook("main_edit_guard", payload, project, tmp_path, **self.ON).returncode == 0

    def test_a_worktree_inside_the_repo_is_guarded_by_its_own_top_level(self, project, tmp_path):
        tree = project / ".claude" / "worktrees" / "w1"
        (tree / "tests").mkdir(parents=True)
        (tree / ".git").write_text("gitdir: elsewhere\n")

        assert self.edit(project, tmp_path, ".claude/worktrees/w1/tests/x.py").returncode == 2
        assert self.edit(project, tmp_path, ".claude/worktrees/w1/docs/x.py").returncode == 0

    def test_a_checkout_outside_the_project_is_guarded_too(self, project, tmp_path):
        other = tmp_path / "scratch" / "checkout"
        (other / ".git").mkdir(parents=True)
        payload = {"tool_name": "Edit", "tool_input": {"file_path": str(other / "tests" / "x.py")}}

        assert run_hook("main_edit_guard", payload, project, tmp_path, **self.ON).returncode == 2

    @pytest.mark.parametrize(
        "relative", ["nodes/README.md", "emby-plugin/docs/guide.md", "jellyfin-plugin/CHANGELOG.md", "tests/NOTES.md"]
    )
    def test_a_markdown_file_is_allowed_anywhere(self, project, tmp_path, relative):
        assert self.edit(project, tmp_path, relative).returncode == 0

    def test_a_dotdot_path_that_resolves_into_the_package_is_denied(self, project, tmp_path):
        result = self.edit(project, tmp_path, "docs/../media_preview_generator/x.py")

        assert result.returncode == 2

    def test_a_link_into_the_package_is_denied(self, project, tmp_path):
        (project / "media_preview_generator").mkdir()
        (project / "docs").mkdir()
        (project / "docs" / "link.py").symlink_to(project / "media_preview_generator" / "x.py")

        assert self.edit(project, tmp_path, "docs/link.py").returncode == 2

    @pytest.mark.parametrize("env", [{}, {"MPG_REQUIRE_IMPLEMENTER": "0"}, {"MPG_REQUIRE_IMPLEMENTER": ""}])
    def test_it_does_nothing_unless_the_switch_is_one(self, project, tmp_path, env):
        result = self.edit(project, tmp_path, "tests/test_x.py", env=env)

        assert result.returncode == 0

    @pytest.mark.parametrize(
        "payload",
        [
            {},
            {"tool_input": None},
            {"tool_input": {}},
            {"tool_input": {"file_path": 5}},
            {"tool_input": {"file_path": ""}},
        ],
    )
    def test_a_missing_or_odd_payload_fails_open(self, project, tmp_path, payload):
        assert run_hook("main_edit_guard", payload, project, tmp_path, **self.ON).returncode == 0

    def test_settings_turn_it_on_and_wire_it_to_every_edit_tool(self):
        settings = json.loads((REPO / ".claude" / "settings.json").read_text())

        assert settings["env"]["MPG_REQUIRE_IMPLEMENTER"] == "1"
        entry = next(
            e for e in settings["hooks"]["PreToolUse"] if any("main_edit_guard.py" in h["command"] for h in e["hooks"])
        )
        assert entry["matcher"] == "Edit|Write|MultiEdit|NotebookEdit"
        assert entry["hooks"][0]["timeout"] == 10

    def test_it_is_a_gate_file_so_a_pull_request_can_not_loosen_it_unreviewed(self):
        spec = importlib.util.spec_from_file_location("ai_review", REPO / "scripts" / "ai_review.py")
        ai_review = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(ai_review)

        assert ai_review.is_gate_file(".claude/hooks/main_edit_guard.py")


class TestPytestSerialize:
    """A pytest run is refused only while another pytest process works in the same repo."""

    PAYLOAD = json.dumps({"tool_name": "Bash", "tool_input": {"command": "pytest tests/test_x.py"}})

    def _hook(self, project: Path) -> str:
        env = {**clean_env(), "CLAUDE_PROJECT_DIR": str(project), "PYTHONDONTWRITEBYTECODE": "1"}
        done = subprocess.run(
            ["bash", str(HOOKS / "pytest-serialize.sh")],
            input=self.PAYLOAD,
            capture_output=True,
            text=True,
            env=env,
            cwd=project,
            timeout=30,
        )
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


def test_every_hook_script_compiles():
    for script in HOOKS.glob("*.py"):
        compile(script.read_text(), str(script), "exec")
