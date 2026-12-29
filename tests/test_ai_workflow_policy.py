"""Rules for the workflows that run Claude, each learned from a real failure in a sibling repo.

- An empty `--tools ""` is dropped by claude-code-action's argument parser, which left the triage model with
  every built-in tool and no structured answer. Write `--tools=`.
- A Claude run that a stranger's text can reach must either be started only by the owner or have no tools.
- The triage model reads a stranger's issue, so it runs once, when the issue is opened, and the code that writes
  to the issue does so as the bot app, never as the job's own token.
- Every job that runs Claude holds a token or a subscription secret, so its network is limited to a short list.
- The CLI replaces `@/some/file` in a prompt with that file's contents, even with no tools, so every job that runs it
  turns that off.
"""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.tooling

ROOT = Path(__file__).parents[1]
WORKFLOW_DIR = ROOT / ".github" / "workflows"
WORKFLOWS = sorted(WORKFLOW_DIR.glob("*.yml"))
BOT_WORKFLOWS = [WORKFLOW_DIR / name for name in ("claude.yml", "triage.yml", "stale.yml")]
# Events whose payload or target can carry text from someone without write access, in a run that holds secrets.
# `pull_request` stays out: a fork's run of it gets none.
UNTRUSTED_EVENTS = {
    "issues",
    "issue_comment",
    "pull_request_review_comment",
    "pull_request_review",
    "pull_request_target",
    "workflow_run",
    "discussion",
    "discussion_comment",
}
NEEDS_JQ = pytest.mark.skipif(shutil.which("jq") is None, reason="runs a workflow step that calls jq")


def _load(name: str) -> dict:
    data = yaml.safe_load((WORKFLOW_DIR / name).read_text())
    # YAML 1.1 reads the bare key `on` as True.
    data["on"] = data.pop(True, data.get("on"))
    return data


def _step(workflow: str, job: str, id_or_name: str) -> dict:
    """The one step of a workflow's job with this id or name."""
    steps = _load(workflow)["jobs"][job]["steps"]
    (step,) = [s for s in steps if id_or_name in (s.get("id"), s.get("name"))]
    return step


def _fake_gh(tmp_path: Path, body: str) -> dict[str, str]:
    """Write a `gh` made of the shell script `body` and return an environment that finds it first."""
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    gh = fake_bin / "gh"
    gh.write_text("#!/bin/sh\n" + body)
    gh.chmod(0o755)
    return {**os.environ, "PATH": f"{fake_bin}:{os.environ['PATH']}"}


def _runs_claude(job: dict) -> list[str]:
    """The text of every step in the job that runs Claude: the action's args or a `claude -p` command."""
    found = []
    for step in job.get("steps", []):
        if "anthropics/claude-code-action" in str(step.get("uses", "")):
            found.append(str(step.get("with", {}).get("claude_args", "")))
        elif 'claude" -p' in str(step.get("run", "")) or "claude -p" in str(step.get("run", "")):
            found.append(str(step["run"]))
    return found


def _claude_jobs() -> list[tuple[str, str, dict]]:
    return [
        (path.name, name, job)
        for path in WORKFLOWS
        for name, job in _load(path.name)["jobs"].items()
        if _runs_claude(job)
    ]


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_no_workflow_passes_an_empty_tools_value(path):
    assert not re.search(r"""--tools[ =]*(""|'')""", path.read_text()), (
        "write --tools= : the action drops an empty value"
    )


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_claude_on_untrusted_events_is_owner_only_or_has_no_tools(path):
    workflow = _load(path.name)
    triggers = set(workflow["on"]) if isinstance(workflow["on"], dict) else {workflow["on"]}
    if not triggers & UNTRUSTED_EVENTS:
        return
    for name, job in workflow["jobs"].items():
        for invocation in _runs_claude(job):
            owner_only = "author_association == 'OWNER'" in str(job.get("if", ""))
            assert owner_only or "--tools=" in invocation.split(), f"{path.name}:{name} runs Claude with tools"


def test_no_prompt_can_pull_in_a_file_by_mentioning_it():
    # On the job, not the step: ai-review.yml also runs the CLI from inside ai_review.py.
    jobs = _claude_jobs()

    assert {name for name, _, _ in jobs} == {"ai-review.yml", "claude.yml", "triage.yml"}
    for workflow, name, job in jobs:
        assert job.get("env", {}).get("CLAUDE_CODE_DISABLE_FILE_MENTIONS") == "1", f"{workflow}:{name}"


def _normalized(expression: object) -> str:
    return " ".join(str(expression).split())


# The exact gates. Any extra clause, such as `|| contains(github.event.comment.body, '@claude')`, is a way for a
# stranger's comment to start a job that holds tools, so a change here has to be a change to this test too.
CLAUDE_GATE = _normalized(
    """
    (github.event_name == 'issue_comment' && contains(github.event.comment.body, '@claude')
      && github.event.comment.author_association == 'OWNER') ||
    (github.event_name == 'pull_request_review_comment' && contains(github.event.comment.body, '@claude')
      && github.event.comment.author_association == 'OWNER') ||
    (github.event_name == 'pull_request_review' && contains(github.event.review.body, '@claude')
      && github.event.review.author_association == 'OWNER')
    """
)
CLASSIFY_GATE = "github.event_name == 'workflow_dispatch' || github.event.action == 'opened'"


def _gate_is_exact(job: dict, expected: str) -> bool:
    return _normalized(job["if"]) == expected


def test_the_owners_agent_starts_only_from_the_owners_comments():
    workflow = _load("claude.yml")

    assert _gate_is_exact(workflow["jobs"]["claude"], CLAUDE_GATE)
    assert "pull_request_target" not in workflow["on"]


def test_the_triage_model_job_runs_only_for_a_new_issue_or_a_dispatch():
    job = _load("triage.yml")["jobs"]["classify"]

    assert _gate_is_exact(job, CLASSIFY_GATE)


def test_the_owners_agent_runs_without_secrets_in_subprocesses():
    job = _load("claude.yml")["jobs"]["claude"]

    assert job["env"]["CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"] == "1"
    assert job["env"]["DISABLE_TELEMETRY"] == "1"
    assert job["env"]["DISABLE_ERROR_REPORTING"] == "1"
    assert job["permissions"] == {"contents": "read", "pull-requests": "read", "id-token": "write"}
    (invocation,) = _runs_claude(job)
    assert "--model sonnet" in invocation
    assert "--allowedTools" in invocation


def _mode_outputs(body: str, tmp_path: Path, fork: str | None = None, sha: str | None = None) -> dict[str, str]:
    """Run claude.yml's mode step for a comment body and return what it writes (deny, and note when non-empty).

    `fork` sets FORK as the fork step's output would; None leaves it unset."""
    step = _step("claude.yml", "claude", "mode")
    out = tmp_path / "out"
    env = {k: v for k, v in os.environ.items() if k != "FORK"}
    if fork is not None:
        env["FORK"] = fork
    if sha is not None:
        env["SHA"] = sha
    subprocess.run(
        ["bash", "-c", step["run"]],
        env={**env, "BODY": body, "GITHUB_OUTPUT": str(out)},
        check=True,
        capture_output=True,
    )
    return dict(line.split("=", 1) for line in out.read_text().splitlines())


def _denied_tools(body: str, tmp_path: Path, fork: str | None = None) -> set[str]:
    """The tools the mode step denies for a comment body."""
    return set(_mode_outputs(body, tmp_path, fork)["deny"].split(","))


def test_the_agents_deny_list_comes_only_from_the_mode_step():
    (invocation,) = _runs_claude(_load("claude.yml")["jobs"]["claude"])
    assert '--disallowedTools "${{ steps.mode.outputs.deny }}"' in invocation


@pytest.mark.parametrize("body", ["@claude go", "@claude deliver", "@claude review", "@claude fix the typo"])
def test_the_owners_agent_cannot_read_the_token_or_install_code(body, tmp_path):
    denied = _denied_tools(body, tmp_path)

    for tool in ("Read", "Grep", "Glob"):
        for target in ("//proc/**", "//sys/**", "./.git/config"):
            assert f"{tool}({target})" in denied
    assert "Bash(pip install *)" in denied
    assert "Bash(python -m *)" in denied


READ_ONLY = {
    "Edit",
    "Write",
    "MultiEdit",
    "NotebookEdit",
    "mcp__github_file_ops__commit_files",
    "Bash(git commit *)",
    "Bash(git push *)",
    "Bash(pytest *)",
    "Bash(python *)",
    "Bash(ruff *)",
    "Bash(git diff --no-index*)",
    "Bash(git * --output*)",
    "Bash(git diff */dev/null*)",
    "Bash(git diff *.git*)",
    "Bash(git diff *--no-index*)",
}


@pytest.mark.parametrize(
    "body",
    [
        "@claude deliver",
        "@Claude Deliver",
        "@claude deliver\nplease",
        "@claude review",
        "Thanks. @claude review this one",
        "@claude, review",
        "@claude: deliver",
        "@claude please deliver",
        "@claude, please review",
        "@claude:  Please  Review this",
    ],
)
def test_deliver_and_review_runs_cannot_edit_commit_or_run_tests(body, tmp_path):
    assert READ_ONLY <= _denied_tools(body, tmp_path)


@pytest.mark.parametrize(
    "body",
    [
        "@claude go",
        "@claude go, answers: 1 yes",
        "@claude, please go",
        "@Claude GO",
        "@claude go.",
        "@claude go!",
        "Thanks. @claude go",
        "@claude go\r\nanswers below",
    ],
)
def test_only_go_may_edit(body, tmp_path):
    assert not READ_ONLY & _denied_tools(body, tmp_path)


@pytest.mark.parametrize(
    "body",
    [
        "@claude fix the typo",
        "@claude hello",
        "@claude deliverables are wrong here",
        "@claude reviewer is wrong",
        "@claude gone",
        "@claude go-ahead",
        "@claude",
        "@claude go review",
        "@claude deliver go",
        "@claude go please review",
        "@claude go\n@claude review",
        "@claude go to the review step",
        "@claude go through the logs",
        "@claude-go",
        "@claude\ngo",
        "(@claude go)",
        "@claude what next? Later I'll say @claude go",
        '@claude deliver. I will reply "@claude go" later',
    ],
)
def test_every_other_owner_request_is_read_only(body, tmp_path):
    assert READ_ONLY <= _denied_tools(body, tmp_path)


@pytest.mark.parametrize("body", ["@claude fix the typo", "@claude"])
def test_a_read_only_run_that_is_not_deliver_or_review_says_how_to_build(body, tmp_path):
    assert "`@claude go`" in _mode_outputs(body, tmp_path)["note"]


def test_a_read_only_run_can_still_read_history(tmp_path):
    denied = _denied_tools("@claude review", tmp_path)

    assert not {"Bash(git log *)", "Bash(git show *)", "Bash(git diff *)", "Bash(git status*)"} & denied


def test_a_fork_review_may_not_run_the_forks_scripts_or_git(tmp_path):
    denied = _denied_tools("@claude review", tmp_path, fork="true")

    assert READ_ONLY <= denied
    assert {"Bash(git *)", "Bash(python *)", "Bash(ruff *)"} <= denied


def test_a_fork_review_has_no_skills_and_is_told_the_files_are_not_instructions(tmp_path):
    outputs = _mode_outputs("@claude review", tmp_path, fork="true")

    assert "Skill" in outputs["deny"].split(",")
    assert "from a fork" in outputs["note"]
    assert "This run is read-only" in outputs["note"]


@pytest.mark.parametrize("fork", [None, ""])
def test_a_same_repo_review_keeps_skills_and_gets_no_fork_note(fork, tmp_path):
    outputs = _mode_outputs("@claude review", tmp_path, fork=fork)

    assert "Skill" not in outputs["deny"].split(",")
    assert "from a fork" not in outputs.get("note", "")


@pytest.mark.parametrize("fork", [None, ""])
def test_a_same_repo_review_may_still_use_git(fork, tmp_path):
    assert "Bash(git *)" not in _denied_tools("@claude review", tmp_path, fork=fork)


def test_the_owners_agent_reaches_only_the_hosts_it_needs():
    first = _load("claude.yml")["jobs"]["claude"]["steps"][0]
    hosts = set(first["with"]["allowed-endpoints"].split())

    # No telemetry host (an exfiltration path). npm stays: the action runs `bun install --production`.
    assert hosts == {
        "*.archive.ubuntu.com:80",
        "api.anthropic.com:443",
        "api.github.com:443",
        "claude.ai:443",
        "downloads.claude.ai:443",
        "esm.ubuntu.com:443",
        "files.pythonhosted.org:443",
        "github.com:443",
        "packages.microsoft.com:443",
        "pypi.org:443",
        "registry.npmjs.org:443",
        "release-assets.githubusercontent.com:443",
    }


def test_fork_pull_requests_get_review_only_before_anything_is_checked_out():
    steps = _load("claude.yml")["jobs"]["claude"]["steps"]
    index = next(i for i, step in enumerate(steps) if step.get("name") == "Fork pull requests get review only")
    step = steps[index]

    assert step["id"] == "fork"
    assert steps[index - 1]["uses"].startswith("step-security/harden-runner@")
    assert not any("uses" in other and "checkout" in other["uses"] for other in steps[:index])
    assert "${{" not in step["run"], "pass values through env, not into the script"
    assert 'gh api "repos/$REPO/pulls/$NUMBER" --jq .head.repo.full_name' in step["run"]
    assert '[ "$head" = "$REPO" ] && exit 0' in step["run"] and "exit 1" in step["run"]
    assert set(step["env"]) == {"GH_TOKEN", "REPO", "EVENT", "NUMBER", "BODY"}


@pytest.mark.parametrize(
    ("head", "event", "body", "exit_code", "fork_output"),
    [
        ("owner/repo", "issue_comment", "@claude go", 0, False),
        ("owner/repo", "pull_request_review", "@claude review", 0, False),
        ("someone/repo", "issue_comment", "@claude review", 0, True),
        ("someone/repo", "issue_comment", "@claude, review", 0, True),
        ("someone/repo", "issue_comment", "@claude: review", 0, True),
        ("someone/repo", "issue_comment", "@claude please review", 0, True),
        ("someone/repo", "issue_comment", "@claude, please review this", 0, True),
        ("someone/repo", "issue_comment", "@claude reviewer", 1, False),
        ("someone/repo", "issue_comment", "@claude, please deliver", 1, False),
        ("someone/repo", "issue_comment", "@claude go", 1, False),
        ("someone/repo", "pull_request_review", "@claude review", 1, False),
        ("someone/repo", "pull_request_review_comment", "@claude review", 1, False),
    ],
)
def test_the_fork_step_lets_only_a_review_comment_on_the_conversation_through(
    head, event, body, exit_code, fork_output, tmp_path
):
    _run_fork_step(head, event, body, "a.py", exit_code, fork_output, tmp_path)


@pytest.mark.parametrize(
    ("head", "files", "exit_code", "fork_output"),
    [
        ("someone/repo", "a.py", 0, True),
        ("someone/repo", "a.py\ntests/CLAUDE.md", 1, False),
        ("someone/repo", "pkg/agents.md", 1, False),
        ("someone/repo", "CLAUDE.local.md", 1, False),
        ("someone/repo", "AGENTS.md", 1, False),
        ("someone/repo", "docs/claude-md-guide.md", 0, True),
        ("owner/repo", "tests/CLAUDE.md", 0, False),
    ],
)
def test_a_fork_pull_request_that_changes_agent_instruction_files_is_refused(
    head, files, exit_code, fork_output, tmp_path
):
    _run_fork_step(head, "issue_comment", "@claude review", files, exit_code, fork_output, tmp_path)


GOOD_SHA = "0123456789abcdef0123456789abcdef01234567"


def _run_fork_step(
    head, event, body, files, exit_code, fork_output, tmp_path, sha=GOOD_SHA, changed=None
) -> subprocess.CompletedProcess:
    """Run the fork step with a fake `gh` that answers the head lookup, the sha and count, and the files listing."""
    listing = tmp_path / "files.txt"
    listing.write_text(files + "\n")
    env = _fake_gh(
        tmp_path,
        'case "$*" in\n'
        '  *--paginate*) cat "$FAKE_FILES_PATH" ;;\n'
        '  *.head.repo.full_name*) echo "$FAKE_HEAD" ;;\n'
        '  *changed_files*) echo "$FAKE_SHA $FAKE_CHANGED" ;;\n'
        '  *) echo "unexpected gh call: $*" >&2; exit 2 ;;\n'
        "esac\n",
    )
    out = tmp_path / "out"
    out.touch()

    result = subprocess.run(
        ["bash", "-c", _step("claude.yml", "claude", "fork")["run"]],
        env={
            **env,
            "FAKE_HEAD": head,
            "FAKE_FILES_PATH": str(listing),
            "FAKE_SHA": sha,
            "FAKE_CHANGED": str(len(files.splitlines()) if changed is None else changed),
            "REPO": "owner/repo",
            "NUMBER": "7",
            "EVENT": event,
            "BODY": body,
            "GITHUB_OUTPUT": str(out),
        },
        capture_output=True,
    )

    assert result.returncode == exit_code, result.stderr
    assert ("fork=true" in out.read_text().splitlines()) is fork_output
    if fork_output:
        assert f"sha={sha}" in out.read_text().splitlines()
    return result


def test_a_long_file_list_cannot_hide_an_instruction_file_behind_a_pipe(tmp_path):
    # Under pipefail `printf | grep -q` fails open: printf dies of SIGPIPE once grep stops at the first match.
    files = "\n".join(["0/CLAUDE.md"] + [f"src/{i:04d}/" + "x" * 190 + ".py" for i in range(5000)])
    assert len(files) > 1_000_000

    _run_fork_step("someone/repo", "issue_comment", "@claude review", files, 1, False, tmp_path)


def test_a_long_comment_still_counts_as_a_review_request(tmp_path):
    body = "@claude review\n" + "padding " * 10000

    _run_fork_step("someone/repo", "issue_comment", body, "a.py", 0, True, tmp_path)


@pytest.mark.parametrize(("changed", "exit_code"), [(2999, 0), (3000, 1), ("lots", 1), ("", 1)])
def test_a_fork_pull_request_with_too_many_files_to_check_is_refused(changed, exit_code, tmp_path):
    _run_fork_step(
        "someone/repo", "issue_comment", "@claude review", "a.py", exit_code, exit_code == 0, tmp_path, changed=changed
    )


@pytest.mark.parametrize("sha", ["unknown", "0123456789ABCDEF0123456789ABCDEF01234567", "abc123", ""])
def test_a_fork_step_that_cannot_read_the_head_commit_refuses(sha, tmp_path):
    _run_fork_step("someone/repo", "issue_comment", "@claude review", "a.py", 1, False, tmp_path, sha=sha)


def test_an_instruction_file_in_a_non_ascii_folder_is_refused(tmp_path):
    _run_fork_step("someone/repo", "issue_comment", "@claude review", "docs/\u00e9/CLAUDE.md", 1, False, tmp_path)


@pytest.mark.parametrize("step_id", ["fork", "mode"])
def test_no_check_on_untrusted_text_pipes_into_grep_q(step_id):
    # Under pipefail `printf | grep -q` fails open on a long input, and a comment can be 64 KB. Use a here-string.
    # Comments may name the pattern, so only the code lines count.
    step = _step("claude.yml", "claude", step_id)
    code = "\n".join(line for line in step["run"].splitlines() if not line.lstrip().startswith("#"))

    assert not re.search(r"\|\s*grep\s+-[a-zA-Z]*q", code)


def test_the_head_is_checked_again_right_before_the_action_runs():
    steps = _load("claude.yml")["jobs"]["claude"]["steps"]
    step = _step("claude.yml", "claude", "Fork head unchanged since the file check")
    index = steps.index(step)

    assert steps[index + 1]["uses"].startswith("anthropics/claude-code-action@")
    assert step["if"] == "steps.fork.outputs.fork == 'true'"
    assert step["env"]["SHA"] == "${{ steps.fork.outputs.sha }}"
    assert "${{" not in step["run"], "pass values through env, not into the script"


@pytest.mark.parametrize(("now", "exit_code"), [(GOOD_SHA, 0), ("f" * 40, 1)])
def test_a_fork_that_pushed_after_the_file_check_is_refused(now, exit_code, tmp_path):
    env = _fake_gh(tmp_path, 'case "$*" in\n  *.head.sha*) echo "$FAKE_NOW" ;;\n  *) exit 2 ;;\nesac\n')

    result = subprocess.run(
        ["bash", "-c", _step("claude.yml", "claude", "Fork head unchanged since the file check")["run"]],
        env={
            **env,
            "FAKE_NOW": now,
            "REPO": "owner/repo",
            "NUMBER": "7",
            "SHA": GOOD_SHA,
        },
        capture_output=True,
    )

    assert result.returncode == exit_code, result.stderr


def test_the_fork_step_reads_names_from_the_files_api():
    run = _step("claude.yml", "claude", "fork")["run"]

    assert "gh api --paginate \"repos/$REPO/pulls/$NUMBER/files\" --jq '.[].filename'" in run


def test_a_fork_review_cannot_read_the_git_folder(tmp_path):
    denied = _denied_tools("@claude review", tmp_path, fork="true")

    for tool in ("Read", "Grep", "Glob"):
        assert {f"{tool}(./.git)", f"{tool}(./.git/**)"} <= denied


@pytest.mark.parametrize("body", ["@claude go", "@claude deliver", "@claude review", "@claude fix the typo"])
def test_a_same_repo_run_denies_searching_the_git_folder_but_not_reading_it(body, tmp_path):
    # Under the bubblewrap sandbox a Read deny can become a sandbox read deny that hides .git from git itself.
    denied = _denied_tools(body, tmp_path)

    for tool in ("Grep", "Glob"):
        assert {f"{tool}(./.git)", f"{tool}(./.git/**)", f"{tool}(./.git/config)"} <= denied
    assert "Read(./.git/config)" in denied
    assert not {"Read(./.git)", "Read(./.git/**)"} & denied


def test_a_fork_review_is_told_which_commit_to_name(tmp_path):
    outputs = _mode_outputs("@claude review", tmp_path, fork="true", sha=GOOD_SHA)

    assert f"Reviewed commit {GOOD_SHA}" in outputs["note"]


def test_the_mode_step_is_given_the_commit_the_fork_step_read():
    step = _step("claude.yml", "claude", "mode")

    assert step["env"]["SHA"] == "${{ steps.fork.outputs.sha }}"


def test_a_very_long_review_comment_still_gets_the_read_only_denies(tmp_path):
    body = "@claude review\n" + "padding " * 10000
    assert len(body) > 64 * 1024

    assert READ_ONLY <= _denied_tools(body, tmp_path)


def test_the_mode_step_is_told_whether_the_pull_request_is_a_fork():
    step = _step("claude.yml", "claude", "mode")

    assert step["env"]["FORK"] == "${{ steps.fork.outputs.fork }}"


def test_the_checkout_takes_the_default_ref_of_this_repository():
    steps = _load("claude.yml")["jobs"]["claude"]["steps"]
    checkouts = [s for s in steps if s.get("uses", "").startswith("actions/checkout@")]

    assert checkouts
    for step in checkouts:
        assert "ref" not in step.get("with", {})
        assert "repository" not in step.get("with", {})


@pytest.mark.parametrize("key", ["restrict_untrusted_prs", "allowed_non_write_users", "allowed_bots"])
def test_the_action_keeps_its_own_untrusted_input_handling(key):
    steps = _load("claude.yml")["jobs"]["claude"]["steps"]
    (action,) = [s for s in steps if s.get("uses", "").startswith("anthropics/claude-code-action@")]

    assert key not in action["with"]


def test_the_action_allows_fork_prs_and_never_runs_the_stop_gate():
    # The gate runs pytest outside the sandbox, on files the run may have edited.
    steps = _load("claude.yml")["jobs"]["claude"]["steps"]
    (action,) = [s for s in steps if s.get("uses", "").startswith("anthropics/claude-code-action@")]

    assert action["with"]["allow_fork_prs"] == "true"
    assert action["env"]["MPG_STOP_GATE"] == "0"


def test_triage_serializes_label_moves_per_job_not_per_workflow():
    workflow = _load("triage.yml")

    assert "concurrency" not in workflow
    for name in ("apply", "closed"):
        concurrency = workflow["jobs"][name]["concurrency"]
        assert "github.event_name" in concurrency["group"], name
        assert "github.event.issue.number" in concurrency["group"], name
        assert concurrency["cancel-in-progress"] is False
    comment = workflow["jobs"]["comment"]["concurrency"]
    assert comment["group"] == "triage-comment-${{ github.event.issue.number }}"
    assert comment["cancel-in-progress"] is False


COMMENT_GATE = _normalized(
    """
    (github.event_name == 'issue_comment' && !github.event.issue.pull_request &&
      (github.event.issue.state == 'open' || contains(github.event.issue.labels.*.name, 'stale')) &&
      github.event.comment.user.type != 'Bot') ||
    (github.event_name == 'issues' && github.event.action == 'edited' && github.event.changes.body &&
      github.event.issue.state == 'open' && github.event.sender.login == github.event.issue.user.login &&
      github.event.issue.author_association != 'OWNER')
    """
)


def test_the_comment_job_runs_for_comments_and_for_the_authors_own_edits_only():
    triage = _load("triage.yml")
    job = triage["jobs"]["comment"]

    assert "edited" in triage["on"]["issues"]["types"]
    assert _gate_is_exact(job, COMMENT_GATE)


def test_the_comment_job_is_skipped_for_dependabot_and_forks():
    condition = " ".join(_load("ai-review.yml")["jobs"]["comment"]["if"].split())

    # The whole condition, so a stray `||` or a flipped comparison fails: a Dependabot or fork run has a
    # read-only token and the comment job would fail on it.
    assert condition == (
        "!cancelled() && github.event.pull_request.draft == false"
        " && github.event.pull_request.head.repo.full_name == github.repository"
        " && github.event.pull_request.user.login != 'dependabot[bot]'"
    )


# Answers the gather step's calls; the paginated issue list goes through the step's own --jq filter.
GATHER_GH = """
case "$*" in
  *--paginate*) for filter; do :; done; jq -r "$filter" "$FAKE_ISSUES" ;;
  *.author_association) echo "$FAKE_ASSOC" ;;
  *.user.login) echo reporter ;;
  "issue view"*|"issue list"*) ;;
  *) echo "unexpected gh call: $*" >&2; exit 2 ;;
esac
"""


@NEEDS_JQ
@pytest.mark.parametrize(
    ("by_author", "by_others", "association", "as_stranger", "runs_model"),
    [
        (5, 0, "NONE", "false", True),
        (6, 0, "NONE", "false", False),
        (1, 14, "NONE", "false", True),
        (1, 15, "NONE", "false", False),
        (3, 15, "OWNER", "false", True),
        (3, 15, "OWNER", "true", False),
    ],
    ids=["author-at-limit", "author-over", "everyone-at-limit", "everyone-over", "owner", "owner-as-stranger"],
)
def test_the_model_runs_only_within_the_daily_issue_limits(
    by_author, by_others, association, as_stranger, runs_model, tmp_path
):
    def issue(login, **extra):
        return {"user": {"login": login}, "author_association": "NONE", "created_at": "2999-01-01T00:00:00Z"} | extra

    counted = [issue("reporter") for _ in range(by_author)] + [issue(f"other{i}") for i in range(by_others)]
    not_counted = [
        issue("reporter", author_association="OWNER"),
        issue("reporter", pull_request={"url": "u"}),
        issue("reporter", created_at="2000-01-01T00:00:00Z"),
    ]
    issues = tmp_path / "issues.json"
    issues.write_text(json.dumps(counted + not_counted))
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "issue_context.py").write_text("")
    env = _fake_gh(tmp_path, GATHER_GH)
    out = tmp_path / "out"

    subprocess.run(
        ["bash", "-c", _step("triage.yml", "classify", "gather")["run"]],
        cwd=tmp_path,
        env={
            **env,
            "FAKE_ISSUES": str(issues),
            "FAKE_ASSOC": association,
            "AS_STRANGER": as_stranger,
            "REPO": "owner/repo",
            "NUMBER": "7",
            "RUNNER_TEMP": str(tmp_path),
            "GITHUB_OUTPUT": str(out),
        },
        check=True,
        capture_output=True,
    )

    assert (out.exists() and "model=true" in out.read_text().splitlines()) is runs_model


def test_the_model_call_loads_no_settings_and_runs_in_an_empty_directory():
    classify = _load("triage.yml")["jobs"]["classify"]
    steps = [step for step in classify["steps"] if _runs_claude({"steps": [step]})]

    assert len(steps) == 1, "one structured call; its words never reach GitHub"
    (step,) = steps
    assert '--setting-sources ""' in step["run"]
    assert 'cd "$(mktemp -d)"' in step["run"]
    assert step["run"].index('cd "$(mktemp -d)"') < step["run"].index("--setting-sources")
    assert "--json-schema" in step["run"]
    assert "--strict-mcp-config" in step["run"].split()


@NEEDS_JQ
def test_no_model_text_is_forwarded_except_as_the_structured_answer(tmp_path):
    cli = tmp_path / "scripts" / "claude-cli" / "node_modules" / ".bin" / "claude"
    cli.parent.mkdir(parents=True)
    answer = {
        "kind": "bug",
        "likely_files": ["FREE TEXT", "media_preview_generator/upgrade.py"],
        "duplicates": [12, 99],
    }
    cli.write_text(f"#!/bin/sh\necho '{json.dumps({'result': 'FREE TEXT', 'structured_output': answer})}'\n")
    cli.chmod(0o755)
    (tmp_path / "bot").mkdir()
    (tmp_path / "bot" / "answer.schema").write_text("{}")
    (tmp_path / "bot" / "prompt.txt").write_text("classify this")
    (tmp_path / "bot" / "others.txt").write_text("#12 [open] Previews are black\n")
    out = tmp_path / "out"
    env = {**os.environ, "GITHUB_WORKSPACE": str(tmp_path), "RUNNER_TEMP": str(tmp_path), "GITHUB_OUTPUT": str(out)}

    for step in ("Classify the issue (no tools)", "answer"):
        run = _step("triage.yml", "classify", step)["run"]
        subprocess.run(["bash", "-c", run], env=env, check=True, capture_output=True, cwd=ROOT)

    opening, answer, closing = out.read_text().splitlines()
    assert opening == f"result<<{closing}"
    assert json.loads(answer) == {
        "kind": "bug",
        "duplicates": [12],
        "likely_files": ["media_preview_generator/upgrade.py"],
    }
    assert _load("triage.yml")["jobs"]["classify"]["outputs"] == {"result": "${{ steps.answer.outputs.result }}"}


def test_the_model_job_checks_out_without_keeping_credentials():
    classify = _load("triage.yml")["jobs"]["classify"]
    checkouts = [step for step in classify["steps"] if str(step.get("uses", "")).startswith("actions/checkout@")]

    assert checkouts
    for step in checkouts:
        assert step["with"]["persist-credentials"] is False


def test_the_triage_model_runs_only_when_an_issue_is_opened():
    # The workflow also fires on comments and on close; a model run there would spend the subscription and post
    # a second first reply.
    jobs = _load("triage.yml")["jobs"]

    assert "github.event.action == 'opened'" in jobs["apply"]["if"]
    assert "action == 'opened'" not in jobs["closed"]["if"]
    assert [name for name, job in jobs.items() if _runs_claude(job)] == ["classify"]


def test_the_issue_bot_writes_as_its_app_and_the_job_token_cannot():
    triage = _load("triage.yml")["jobs"]
    stale = _load("stale.yml")["jobs"]

    for job in (triage["apply"], triage["comment"], triage["closed"], stale["stale"]):
        assert "issues" not in (job.get("permissions") or {})
        mint = next(step for step in job["steps"] if step.get("id") == "bot")
        assert mint["uses"].startswith("actions/create-github-app-token@")
        assert mint["with"]["permission-issues"] == "write"
        assert mint["with"]["private-key"] == "${{ secrets.TRIAGE_APP_PRIVATE_KEY }}"


def test_the_model_job_cannot_write_to_issues_and_holds_the_secret_only_when_it_runs_the_model():
    classify = _load("triage.yml")["jobs"]["classify"]

    assert classify["permissions"] == {"contents": "read", "issues": "read"}
    for step in classify["steps"]:
        holds_secret = "CLAUDE_CODE_OAUTH_TOKEN" in str(step.get("env", {}))
        runs_model = bool(_runs_claude({"steps": [step]}))
        if holds_secret and step.get("id") != "secret":
            assert runs_model, f"step {step.get('name') or step.get('id')} holds the secret without running Claude"


def test_the_cli_installs_from_the_lockfile_without_install_scripts_and_without_the_secret():
    classify = _load("triage.yml")["jobs"]["classify"]
    install = next(step for step in classify["steps"] if "npm ci" in str(step.get("run", "")))

    assert "--ignore-scripts" in install["run"]
    assert "env" not in install
    assert (ROOT / "scripts" / "claude-cli" / "package-lock.json").is_file()


def test_dependabot_only_looks_under_dotgithub_for_actions():
    # GitHub refuses Dependabot pull requests that change files under .github/ for npm, so an entry there fails weekly.
    updates = yaml.safe_load((ROOT / ".github" / "dependabot.yml").read_text())["updates"]
    folders = {u["package-ecosystem"]: u.get("directories") or [u["directory"]] for u in updates}

    assert (ROOT / folders["npm"][0].strip("/") / "package-lock.json").is_file()
    for ecosystem, paths in folders.items():
        if ecosystem != "github-actions":
            assert not [path for path in paths if path.startswith("/.github")], ecosystem


@pytest.mark.parametrize(("workflow", "name", "job"), _claude_jobs(), ids=lambda v: v if isinstance(v, str) else "")
def test_every_job_that_runs_claude_has_harden_runner_in_block_mode(workflow, name, job):
    first = job["steps"][0]

    assert first["uses"].startswith("step-security/harden-runner@"), f"{workflow}:{name}"
    assert first["with"]["egress-policy"] == "block"
    assert first["with"]["allowed-endpoints"].strip()


@pytest.mark.parametrize("path", BOT_WORKFLOWS, ids=lambda p: p.name)
def test_every_action_in_the_bot_workflows_is_pinned_to_a_commit(path):
    for name, job in _load(path.name)["jobs"].items():
        steps = list(job["steps"])
        for step in steps:
            if "uses" not in step:
                continue
            if step["uses"].startswith("./"):
                # An action in this repo is at the commit that was checked out; what it uses in turn is checked here.
                steps += yaml.safe_load((ROOT / step["uses"] / "action.yml").read_text())["runs"]["steps"]
                continue
            ref = step["uses"].split("@", 1)[1]
            assert len(ref) == 40 and set(ref) <= set("0123456789abcdef"), f"{path.name}:{name} {step['uses']}"


def test_the_bot_workflows_start_with_no_permissions_and_grant_them_per_job():
    for path in BOT_WORKFLOWS:
        assert _load(path.name)["permissions"] == {}, path.name


def test_stale_touches_only_issues_waiting_for_a_response():
    stale = _load("stale.yml")["jobs"]["stale"]
    action = next(step for step in stale["steps"] if "actions/stale@" in str(step.get("uses", "")))["with"]

    # The owner's reply sets `waiting response` too, and an accepted idea can stay quiet for months.
    assert action["exempt-issue-labels"].split(",") == ["needs reply", "enhancement"]
    assert action["only-labels"] == "waiting response"
    assert (action["days-before-issue-stale"], action["days-before-issue-close"]) == (14, 7)
    assert action["days-before-pr-stale"] == -1
    assert action["days-before-pr-close"] == -1


@pytest.mark.parametrize(("body", "told"), [("@claude deliver", True), ("@claude go", False)])
def test_read_only_runs_are_told_to_reply_with_the_plan(body, told, tmp_path):
    (invocation,) = _runs_claude(_load("claude.yml")["jobs"]["claude"])
    assert "${{ steps.mode.outputs.note }}" in invocation

    assert ("This run is read-only" in _mode_outputs(body, tmp_path).get("note", "")) is told


def test_headless_runs_wait_for_their_helper_agents():
    assert _load("claude.yml")["jobs"]["claude"]["env"]["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"] == "1"


def test_refused_tool_calls_are_listed_as_escaped_lines_without_a_workflow_command_gap():
    steps = _load("claude.yml")["jobs"]["claude"]["steps"]
    (action,) = [s for s in steps if str(s.get("uses", "")).startswith("anthropics/claude-code-action")]
    assert action["id"] == "claude"
    listing = _step("claude.yml", "claude", "List refused tool calls")

    assert steps[-1] == listing
    assert listing["if"] == "always() && steps.claude.outputs.execution_file != ''"
    assert listing["continue-on-error"] is True
    assert listing["env"]["EXECUTION_FILE"] == "${{ steps.claude.outputs.execution_file }}"
    assert "${{" not in listing["run"]


def test_an_unrelated_label_queues_behind_a_running_review_instead_of_cancelling_it():
    workflow = _load("ai-review.yml")

    assert workflow["concurrency"]["cancel-in-progress"] == "${{ github.event.action != 'labeled' }}"
    assert "labeled" in workflow["on"]["pull_request"]["types"]
    # A skipped required check reads as passing, so no job may skip itself on a label event.
    for job in workflow["jobs"].values():
        assert "labeled" not in str(job.get("if", ""))


@NEEDS_JQ
def test_the_refused_calls_listing_survives_odd_elements(tmp_path):
    denials = [
        "not an object",
        3,
        {"tool_name": "Bash", "tool_input": {"command": "echo a\n::add-mask::b"}},
        {"tool_name": "Read", "tool_input": {"file_path": "/etc/passwd"}},
        {"tool_name": "Skill"},
    ]
    execution = ["text", 1, None, {"type": "assistant"}, {"type": "result", "permission_denials": denials}]
    path = tmp_path / "execution.json"
    path.write_text(json.dumps(execution))

    done = subprocess.run(
        ["bash", "-c", _step("claude.yml", "claude", "List refused tool calls")["run"]],
        env={**os.environ, "EXECUTION_FILE": str(path)},
        check=True,
        capture_output=True,
        text=True,
    )

    assert done.stdout.splitlines() == [
        '"Bash": "echo a\\n::add-mask::b"',
        '"Read": "/etc/passwd"',
        '"Skill": "{}"',
    ]


@pytest.mark.parametrize("name", ["ai-review.yml", "triage.yml"])
def test_a_failure_message_from_the_cli_cannot_open_a_second_workflow_command_line(name):
    text = (WORKFLOW_DIR / name).read_text()

    assert "tr -cd '[:print:]'" in text
    assert "[:print:]\\n" not in text
