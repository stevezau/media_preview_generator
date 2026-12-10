"""Rules for the workflows that run Claude, each learned from a real failure in a sibling repo.

- An empty `--tools ""` is dropped by claude-code-action's argument parser, which left the triage model with
  every built-in tool and no structured answer. Write `--tools=`.
- A Claude run that a stranger's text can reach must either be started only by the owner or have no tools.
- The triage model reads a stranger's issue, so it runs once, when the issue is opened, and the code that writes
  to the issue does so as the bot app, never as the job's own token.
- Every job that runs Claude holds a token or a subscription secret, so its network is limited to a short list.
"""

import json
import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parents[1]
WORKFLOW_DIR = ROOT / ".github" / "workflows"
WORKFLOWS = sorted(WORKFLOW_DIR.glob("*.yml"))
BOT_WORKFLOWS = [
    WORKFLOW_DIR / name for name in ("claude.yml", "triage.yml", "stale.yml", "ai-review-fork.yml", "ai-review-run.yml")
]
# Events whose payload or target can carry text from someone without write access.
UNTRUSTED_EVENTS = {"issues", "issue_comment", "pull_request_review_comment", "pull_request_review", "discussion"}


def _load(name: str) -> dict:
    data = yaml.safe_load((WORKFLOW_DIR / name).read_text())
    # YAML 1.1 reads the bare key `on` as True.
    data["on"] = data.pop(True, data.get("on"))
    return data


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


@pytest.mark.parametrize(
    "mutate",
    [
        lambda gate: gate + " || contains(github.event.comment.body, '@claude')",
        lambda gate: gate + " || github.event_name == 'issues'",
        lambda gate: "true || " + gate,
        lambda gate: gate.replace("== 'OWNER'", "== 'MEMBER'", 1),
        lambda gate: gate.replace("== 'OWNER'", "!= 'NONE'", 1),
        lambda gate: gate.replace("&& github.event.review.author_association == 'OWNER'", "", 1),
        lambda gate: gate.replace("contains(github.event.review.body, '@claude')", "true", 1),
    ],
    ids=["or-comment", "or-issues", "or-true", "member", "not-none", "no-review-owner", "no-review-mention"],
)
def test_a_loosened_owner_gate_is_caught(mutate):
    job = {"if": mutate(str(_load("claude.yml")["jobs"]["claude"]["if"]))}

    assert not _gate_is_exact(job, CLAUDE_GATE)


def test_the_triage_model_job_runs_only_for_a_new_issue_or_a_dispatch():
    job = _load("triage.yml")["jobs"]["classify"]

    assert _gate_is_exact(job, CLASSIFY_GATE)
    assert not _gate_is_exact({"if": job["if"] + " || github.event_name == 'issue_comment'"}, CLASSIFY_GATE)


def test_the_owners_agent_runs_without_secrets_in_subprocesses():
    job = _load("claude.yml")["jobs"]["claude"]

    assert job["env"]["CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"] == "1"
    assert job["env"]["DISABLE_TELEMETRY"] == "1"
    assert job["env"]["DISABLE_ERROR_REPORTING"] == "1"
    assert job["permissions"] == {"contents": "read", "pull-requests": "read", "id-token": "write"}
    (invocation,) = _runs_claude(job)
    assert "--model sonnet" in invocation
    assert "--allowedTools" in invocation


def _mode_outputs(body: str, tmp_path: Path) -> dict[str, str]:
    """Run claude.yml's mode step for a comment body and return what it writes (deny, and note when non-empty)."""
    job = _load("claude.yml")["jobs"]["claude"]
    (step,) = [s for s in job["steps"] if s.get("id") == "mode"]
    out = tmp_path / "out"
    subprocess.run(
        ["bash", "-c", step["run"]],
        env={**os.environ, "BODY": body, "GITHUB_OUTPUT": str(out)},
        check=True,
        capture_output=True,
    )
    return dict(line.split("=", 1) for line in out.read_text().splitlines())


def _denied_tools(body: str, tmp_path: Path) -> set[str]:
    """The tools the mode step denies for a comment body."""
    return set(_mode_outputs(body, tmp_path)["deny"].split(","))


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
    assert READ_ONLY <= _denied_tools(body.replace("\\n", "\n"), tmp_path)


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


@pytest.mark.parametrize("step_id", ["fork", "mode"])
def test_no_check_on_untrusted_text_pipes_into_grep_q(step_id):
    # Under pipefail `printf | grep -q` fails open on a long input, and a comment can be 64 KB. Use a here-string.
    # Comments may name the pattern, so only the code lines count.
    (step,) = [s for s in _load("claude.yml")["jobs"]["claude"]["steps"] if s.get("id") == step_id]
    code = "\n".join(line for line in step["run"].splitlines() if not line.lstrip().startswith("#"))

    assert not re.search(r"\|\s*grep\s+-[a-zA-Z]*q", code)


@pytest.mark.parametrize("body", ["@claude go", "@claude deliver", "@claude review", "@claude fix the typo"])
def test_a_same_repo_run_denies_searching_the_git_folder_but_not_reading_it(body, tmp_path):
    # Under the bubblewrap sandbox a Read deny can become a sandbox read deny that hides .git from git itself.
    denied = _denied_tools(body, tmp_path)

    for tool in ("Grep", "Glob"):
        assert {f"{tool}(./.git)", f"{tool}(./.git/**)", f"{tool}(./.git/config)"} <= denied
    assert "Read(./.git/config)" in denied
    assert not {"Read(./.git)", "Read(./.git/**)"} & denied


def test_a_very_long_review_comment_still_gets_the_read_only_denies(tmp_path):
    body = "@claude review\n" + "padding " * 10000
    assert len(body) > 64 * 1024

    assert READ_ONLY <= _denied_tools(body, tmp_path)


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


def test_labels_are_recomputed_from_state_so_a_cancelled_run_cannot_strand_one():
    # GitHub keeps one pending run per group and cancels older pending ones. That is safe only because every
    # comment run reads the whole history and sets both labels from it, and because `apply` checks for an answer.
    script = (ROOT / "scripts" / "issue_bot.py").read_text()

    assert (
        "plan_reconcile(" in script and "_comments(repo, number)" in script and "_waiting_since(repo, number)" in script
    )
    assert "author_replied=not is_owner and _author_commented(repo, number)" in script
    assert "plan_comment" not in script


COMMENT_GATE = _normalized(
    """
    (github.event_name == 'issue_comment' && !github.event.issue.pull_request &&
      (github.event.issue.state == 'open' || contains(github.event.issue.labels.*.name, 'stale')) &&
      github.event.comment.user.type != 'Bot') ||
    (github.event_name == 'issues' && github.event.action == 'edited' && github.event.changes.body &&
      github.event.issue.state == 'open' && github.event.sender.login == github.event.issue.user.login)
    """
)


def test_the_comment_job_runs_for_comments_and_for_the_authors_own_edits_only():
    triage = _load("triage.yml")
    job = triage["jobs"]["comment"]

    assert "edited" in triage["on"]["issues"]["types"]
    assert _gate_is_exact(job, COMMENT_GATE)
    assert not _gate_is_exact({"if": job["if"] + " || true"}, COMMENT_GATE)
    assert not _gate_is_exact(
        {"if": job["if"].replace("github.event.sender.login == github.event.issue.user.login", "true")}, COMMENT_GATE
    )


def test_the_comment_job_is_skipped_for_dependabot_and_forks():
    condition = " ".join(_load("ai-review.yml")["jobs"]["comment"]["if"].split())

    # The whole condition, so a stray `||` or a flipped comparison fails: a Dependabot or fork run has a
    # read-only token and the comment job would fail on it.
    assert condition == (
        "!cancelled() && github.event.pull_request.draft == false"
        " && github.event.pull_request.head.repo.full_name == github.repository"
        " && github.event.pull_request.user.login != 'dependabot[bot]'"
    )


def test_stale_leaves_alone_issues_someone_has_answered():
    stale = _load("stale.yml")["jobs"]["stale"]
    action = next(step for step in stale["steps"] if "actions/stale@" in str(step.get("uses", "")))["with"]

    assert action["exempt-issue-labels"] == "needs reply"


def _gather_script() -> str:
    classify = _load("triage.yml")["jobs"]["classify"]
    return next(step for step in classify["steps"] if step.get("id") == "gather")["run"]


def test_the_rate_limits_are_in_the_gather_step():
    script = _gather_script()

    assert '"$by_author" -le 2' in script
    assert '"$by_anyone" -le 15' in script
    assert "elif" in script and "No model." in script


def test_the_model_call_loads_no_settings_and_runs_in_an_empty_directory():
    classify = _load("triage.yml")["jobs"]["classify"]
    steps = [step for step in classify["steps"] if _runs_claude({"steps": [step]})]

    assert len(steps) == 1, "one structured call; its words never reach GitHub"
    (step,) = steps
    assert '--setting-sources ""' in step["run"]
    assert 'cd "$(mktemp -d)"' in step["run"]
    assert step["run"].index('cd "$(mktemp -d)"') < step["run"].index("--setting-sources")
    assert "--json-schema" in step["run"]


def test_no_model_text_is_forwarded_except_as_the_structured_answer():
    classify = _load("triage.yml")["jobs"]["classify"]
    answer = next(step for step in classify["steps"] if step.get("id") == "answer")

    assert "answer.json" in answer["run"]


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

    for name in ("classify", "apply"):
        assert "github.event.action == 'opened'" in jobs[name]["if"]
    assert "action == 'opened'" not in jobs["closed"]["if"]
    assert "action == 'opened'" not in jobs["comment"]["if"]
    assert [name for name, job in jobs.items() if _runs_claude(job)] == ["classify"]


def test_the_triage_model_has_no_tools_and_no_project_settings():
    (classify,) = [job for job in _load("triage.yml")["jobs"].values() if _runs_claude(job)]

    for invocation in _runs_claude(classify):
        words = invocation.split()
        assert "--tools=" in words
        assert "--strict-mcp-config" in words
        assert "--setting-sources" in words
        assert '--setting-sources ""' in invocation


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
    assert (ROOT / ".github" / "issue-bot" / "package-lock.json").is_file()


@pytest.mark.parametrize(("workflow", "name", "job"), _claude_jobs(), ids=lambda v: v if isinstance(v, str) else "")
def test_every_job_that_runs_claude_has_harden_runner_in_block_mode(workflow, name, job):
    first = job["steps"][0]

    assert first["uses"].startswith("step-security/harden-runner@"), f"{workflow}:{name}"
    assert first["with"]["egress-policy"] == "block"
    assert first["with"]["allowed-endpoints"].strip()


@pytest.mark.parametrize("path", BOT_WORKFLOWS, ids=lambda p: p.name)
def test_every_job_in_the_bot_workflows_has_harden_runner_in_block_mode(path):
    for name, job in _load(path.name)["jobs"].items():
        if "uses" in job:  # a call to a reusable workflow has no steps; that workflow is tested itself
            continue
        first = job["steps"][0]
        assert first["uses"].startswith("step-security/harden-runner@"), f"{path.name}:{name}"
        assert first["with"]["egress-policy"] == "block"


@pytest.mark.parametrize("path", BOT_WORKFLOWS, ids=lambda p: p.name)
def test_every_action_in_the_bot_workflows_is_pinned_to_a_commit(path):
    for name, job in _load(path.name)["jobs"].items():
        for step in job.get("steps", []):
            if "uses" in step:
                ref = step["uses"].split("@", 1)[1]
                assert len(ref) == 40 and set(ref) <= set("0123456789abcdef"), f"{path.name}:{name} {step['uses']}"


def test_the_bot_workflows_start_with_no_permissions_and_grant_them_per_job():
    for path in BOT_WORKFLOWS:
        assert _load(path.name)["permissions"] == {}, path.name


def test_stale_touches_only_issues_waiting_for_a_response():
    stale = _load("stale.yml")["jobs"]["stale"]
    action = next(step for step in stale["steps"] if "actions/stale@" in str(step.get("uses", "")))["with"]

    assert action["only-labels"] == "waiting response"
    assert (action["days-before-issue-stale"], action["days-before-issue-close"]) == (14, 7)
    assert action["days-before-pr-stale"] == -1
    assert action["days-before-pr-close"] == -1


def test_read_only_runs_are_told_to_reply_with_the_plan(tmp_path):
    job = _load("claude.yml")["jobs"]["claude"]
    (step,) = [s for s in job["steps"] if s.get("id") == "mode"]
    (invocation,) = _runs_claude(job)
    assert "${{ steps.mode.outputs.note }}" in invocation
    for body, told in (("@claude deliver", True), ("@claude go", False)):
        out = tmp_path / f"out-{told}"
        subprocess.run(
            ["bash", "-c", step["run"]], env={**os.environ, "BODY": body, "GITHUB_OUTPUT": str(out)}, check=True
        )
        assert ("note=This run is read-only" in out.read_text()) is told


def test_headless_runs_wait_for_their_helper_agents():
    assert _load("claude.yml")["jobs"]["claude"]["env"]["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"] == "1"


def test_refused_tool_calls_are_listed_as_escaped_lines_without_a_workflow_command_gap():
    steps = _load("claude.yml")["jobs"]["claude"]["steps"]
    (action,) = [s for s in steps if str(s.get("uses", "")).startswith("anthropics/claude-code-action")]
    assert action["id"] == "claude"
    (listing,) = [s for s in steps if s.get("name") == "List refused tool calls"]

    assert steps[-1] is listing
    assert listing["if"] == "always() && steps.claude.outputs.execution_file != ''"
    assert listing["continue-on-error"] is True
    assert listing["env"]["EXECUTION_FILE"] == "${{ steps.claude.outputs.execution_file }}"
    assert "${{" not in listing["run"]
    assert "permission_denials" in listing["run"]
    assert "@json" in listing["run"]


def test_an_unrelated_label_queues_behind_a_running_review_instead_of_cancelling_it():
    workflow = _load("ai-review.yml")

    assert workflow["concurrency"]["cancel-in-progress"] == "${{ github.event.action != 'labeled' }}"
    assert "labeled" in workflow["on"]["pull_request"]["types"]
    # A skipped required check reads as passing, so no job may skip itself on a label event.
    for job in workflow["jobs"].values():
        assert "labeled" not in str(job.get("if", ""))


def test_the_header_does_not_claim_subprocesses_have_no_secrets():
    text = re.sub(r"\s*\n#\s*", " ", (WORKFLOW_DIR / "claude.yml").read_text())

    assert "Subprocesses get no secrets" not in text
    assert "a GitHub token stays reachable" in text


def test_the_refused_calls_listing_survives_odd_elements():
    (listing,) = [
        s for s in _load("claude.yml")["jobs"]["claude"]["steps"] if s.get("name") == "List refused tool calls"
    ]

    assert "(.tool_name | @json)" in listing["run"]
    assert ".tool_input? // {}" in listing["run"]


@pytest.mark.parametrize("name", ["ai-review-run.yml", "triage.yml"])
def test_a_failure_message_from_the_cli_cannot_open_a_second_workflow_command_line(name):
    text = (WORKFLOW_DIR / name).read_text()

    assert "tr -cd '[:print:]'" in text
    assert "[:print:]\\n" not in text


# claude.yml hands fork pull requests to ai-review-fork.yml.
SKIP = "steps.fork.outputs.skip != 'true'"


def _claude_steps() -> list[dict]:
    return _load("claude.yml")["jobs"]["claude"]["steps"]


def _fork_step() -> dict:
    (step,) = [s for s in _claude_steps() if s.get("id") == "fork"]
    return step


def _run_claude_fork_step(head: str, event: str, body: str, tmp_path: Path) -> tuple[int, list[str], str]:
    """Run claude.yml's fork step with a fake `gh` that answers the head lookup; (exit code, outputs, stderr)."""
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    gh = fake_bin / "gh"
    gh.write_text('#!/bin/sh\ncase "$*" in\n  *.head.repo.full_name*) echo "$FAKE_HEAD" ;;\n  *) exit 2 ;;\nesac\n')
    gh.chmod(0o755)
    out = tmp_path / "out"
    out.touch()
    done = subprocess.run(
        ["bash", "-c", _fork_step()["run"]],
        env={
            **os.environ,
            "PATH": f"{fake_bin}:{os.environ['PATH']}",
            "FAKE_HEAD": head,
            "REPO": "owner/repo",
            "NUMBER": "7",
            "EVENT": event,
            "BODY": body,
            "GITHUB_OUTPUT": str(out),
        },
        capture_output=True,
        text=True,
    )
    return done.returncode, out.read_text().splitlines(), done.stdout + done.stderr


@pytest.mark.parametrize("event", ["issue_comment", "pull_request_review", "pull_request_review_comment"])
@pytest.mark.parametrize("body", ["@claude go", "@claude review", "@claude deliver", "anything"])
def test_a_same_repo_pull_request_is_not_touched_by_the_fork_step(event, body, tmp_path):
    code, outputs, _ = _run_claude_fork_step("owner/repo", event, body, tmp_path)

    assert code == 0
    assert outputs == []


@pytest.mark.parametrize(
    "body",
    [
        "@claude review",
        "@claude, review",
        "@claude: review",
        "@claude please review",
        "@claude, please review this",
        "@claude review\n" + "padding " * 10000,
    ],
)
def test_a_review_comment_on_a_fork_is_left_to_the_fork_review_workflow(body, tmp_path):
    code, outputs, _ = _run_claude_fork_step("someone/repo", "issue_comment", body, tmp_path)

    assert code == 0
    assert outputs == ["skip=true"]


@pytest.mark.parametrize(
    ("event", "body"),
    [
        ("issue_comment", "@claude go"),
        ("issue_comment", "@claude reviewer"),
        ("issue_comment", "@claude, please deliver"),
        ("issue_comment", "@claude fix the typo"),
        ("pull_request_review", "@claude review"),
        ("pull_request_review_comment", "@claude review"),
    ],
)
def test_any_other_request_on_a_fork_fails_with_a_pointer(event, body, tmp_path):
    code, outputs, text = _run_claude_fork_step("someone/repo", event, body, tmp_path)

    assert code == 1
    assert outputs == []
    assert "AI review (fork)" in text


def test_every_step_after_the_fork_step_waits_for_it_except_the_refused_calls_list():
    steps = _claude_steps()
    after = steps[steps.index(_fork_step()) + 1 :]
    ungated = [s.get("name") or s.get("uses") or s.get("run") for s in after if SKIP not in str(s.get("if", ""))]

    assert ungated == ["List refused tool calls"]
    assert "${{" not in _fork_step()["run"], "pass values through env, not into the script"
    assert _claude_steps().index(_fork_step()) == 1


def test_the_owners_agent_no_longer_checks_out_or_reviews_a_fork():
    text = (WORKFLOW_DIR / "claude.yml").read_text()
    (action,) = [s for s in _claude_steps() if s.get("uses", "").startswith("anthropics/claude-code-action@")]

    assert "allow_fork_prs" not in action["with"]
    assert "MPG_STOP_GATE" not in text
    assert "FORK" not in text.replace("FORK_", "")


# ai-review-fork.yml: the owner's `@claude review` on a fork pull request. The reviewers and the aggregate are
# ai-review-run.yml's, which ai-review.yml calls too.
FORK_WORKFLOW = "ai-review-fork.yml"
RUN_WORKFLOW = "ai-review-run.yml"
OWNER = "github.event.comment.author_association == 'OWNER'"


def _fork_jobs() -> dict[str, dict]:
    return _load(FORK_WORKFLOW)["jobs"]


def _fork_steps(job: str) -> list[dict]:
    return _fork_jobs()[job]["steps"]


def _run_steps(job: str) -> list[dict]:
    return _load(RUN_WORKFLOW)["jobs"][job]["steps"]


def test_the_fork_review_starts_only_from_a_new_comment_and_has_no_target_trigger():
    workflow = _load(FORK_WORKFLOW)

    assert workflow["on"] == {"issue_comment": {"types": ["created"]}}
    assert "pull_request_target" not in (WORKFLOW_DIR / FORK_WORKFLOW).read_text()
    assert workflow["permissions"] == {}
    assert workflow["concurrency"]["cancel-in-progress"] is False


def test_only_the_owners_review_comments_share_a_concurrency_group_and_everyone_elses_get_their_own():
    group = _normalized(_load(FORK_WORKFLOW)["concurrency"]["group"])
    # `ai-review-fork-<number>-${{ <owner and mentions claude> && 'owner' || github.run_id }}`
    match = re.fullmatch(
        r"ai-review-fork-\$\{\{ github\.event\.issue\.number \}\}-\$\{\{ (.+) && 'owner' \|\| github\.run_id \}\}",
        group,
    )

    assert match, group
    condition = match.group(1)
    # The same condition as the job `if`, so another owner comment can't replace a queued review.
    assert condition == f"github.event.issue.pull_request && {OWNER} && contains(github.event.comment.body, '@claude')"
    # `a && b && 'owner' || run_id` is `owner` only when both hold; anything else gets the unique run id, so a
    # stranger's (or an unrelated) comment can't cancel or replace the owner's queued run.
    assert "||" not in condition


@pytest.mark.parametrize("job", ["pin-select", "refuse", "review", "report", "rerun-refused"])
def test_every_fork_review_job_needs_the_owners_comment_on_a_pull_request(job):
    condition = _normalized(_fork_jobs()[job]["if"])

    assert "github.event.issue.pull_request" in condition
    assert OWNER in condition
    assert "||" not in condition


def test_the_first_job_also_needs_the_comment_to_mention_claude():
    assert "contains(github.event.comment.body, '@claude')" in _normalized(_fork_jobs()["pin-select"]["if"])


def test_a_re_run_reviews_nothing_and_says_to_comment_again():
    jobs = _fork_jobs()
    for name, job in jobs.items():
        condition = _normalized(job["if"])
        if name == "rerun-refused":
            assert "github.run_attempt > 1" in condition
        else:
            assert "github.run_attempt == 1" in condition, name
    steps = jobs["rerun-refused"]["steps"]
    comment = next(s for s in steps if "run" in s)["run"]
    assert "Comment \\`@claude review\\` again." in comment
    assert jobs["rerun-refused"]["permissions"] == {"contents": "read", "pull-requests": "write"}
    assert "secrets." not in str(jobs["rerun-refused"])


def test_the_review_job_calls_the_shared_workflow_the_pull_request_workflow_calls_too():
    mine, theirs = _fork_jobs()["review"], _load("ai-review.yml")["jobs"]["review"]

    assert mine["uses"] == theirs["uses"] == f"./.github/workflows/{RUN_WORKFLOW}"
    assert mine["permissions"] == theirs["permissions"] == {"contents": "read"}
    assert mine["secrets"] == theirs["secrets"] == {"CLAUDE_CODE_OAUTH_TOKEN": "${{ secrets.CLAUDE_CODE_OAUTH_TOKEN }}"}
    # The fork flow leaves gate_ref empty, so its gate is the default branch's; the pull request flow pins the base.
    assert set(mine["with"]) | {"gate_ref"} == set(theirs["with"])
    assert theirs["with"]["gate_ref"] == "${{ github.event.pull_request.base.sha }}"
    assert mine["with"]["fork"] is True and theirs["with"]["fork"] is False
    for key in ("head_sha", "base_sha", "base_ref", "number", "reviewers", "mode", "gate_files"):
        assert mine["with"][key] == f"${{{{ needs.pin-select.outputs.{key} }}}}", key
    assert mine["with"]["select_result"] == "${{ needs.pin-select.result }}"
    assert "proceed == 'true'" in _normalized(mine["if"])


def test_no_fork_review_job_can_write_to_contents_or_get_an_id_token():
    for path in (FORK_WORKFLOW, RUN_WORKFLOW):
        assert "id-token" not in (WORKFLOW_DIR / path).read_text()
    for name, job in _fork_jobs().items():
        assert job["permissions"].get("contents") == "read", name
    assert {n for n, j in _fork_jobs().items() if "checks" in j["permissions"]} == {"report"}
    assert _fork_jobs()["report"]["permissions"] == {"contents": "read", "pull-requests": "write", "checks": "write"}
    assert _fork_jobs()["pin-select"]["permissions"] == {"contents": "read", "actions": "read"}
    assert _fork_jobs()["refuse"]["permissions"] == {"contents": "read", "pull-requests": "write"}
    assert _fork_jobs()["review"]["permissions"] == {"contents": "read"}
    for job in _load(RUN_WORKFLOW)["jobs"].values():
        assert job["permissions"] == {"contents": "read"}


def test_the_subscription_secret_reaches_only_the_shared_review_job_and_only_where_needed():
    for job in ("pin-select", "refuse", "report", "rerun-refused"):
        assert "secrets." not in str(_fork_jobs()[job]), job
    assert "secrets." not in str(_load(FORK_WORKFLOW)["on"])
    assert "secrets." not in str(_load(RUN_WORKFLOW)["jobs"]["aggregate"])
    holders = [s.get("name") or s.get("id") for s in _run_steps("review") if "secrets." in str(s)]
    assert holders == [
        "secret",
        "Review (Read, Grep and Glob only)",
        "Verify high-severity findings (Read, Grep and Glob only)",
    ]
    token_env = [s.get("name") for s in _run_steps("review") if "CLAUDE_CODE_OAUTH_TOKEN" in s.get("env", {})]
    assert token_env == [
        "Review (Read, Grep and Glob only)",
        "Verify high-severity findings (Read, Grep and Glob only)",
    ]


def test_the_model_runs_with_read_grep_and_glob_only_and_no_settings():
    invocations = _runs_claude(_load(RUN_WORKFLOW)["jobs"]["review"])

    assert len(invocations) == 1
    assert '--tools "Read,Grep,Glob"' in invocations[0]
    assert "Bash" not in invocations[0].replace("Bash(", "")
    assert "--strict-mcp-config" in invocations[0]
    assert '--setting-sources ""' in invocations[0]
    assert '$(python3 -I "$GITHUB_WORKSPACE/gate/scripts/ai_review.py" deny-rules)' in invocations[0]


def test_the_fork_flow_checks_out_only_the_default_branch_and_the_head_comes_through_this_repositorys_pull_ref():
    for path in (FORK_WORKFLOW, RUN_WORKFLOW):
        text = (WORKFLOW_DIR / path).read_text()
        assert "clone_url" not in text and "head.repo" not in text, "the fork's URL is never fetched"
    # An issue_comment job runs scripts only from the default branch: no checkout names a ref, and the head is
    # fetched by a git step, so no checkout action takes a value the pull request controls.
    for job, spec in _fork_jobs().items():
        for step in spec.get("steps", []):
            if str(step.get("uses", "")).startswith("actions/checkout@"):
                assert "ref" not in step["with"], f"{job}: {step['with']}"
                assert step["with"]["path"] in ("trusted", "gate")
    fetch = next(s for s in _fork_steps("pin-select") if s.get("name") == "Fetch the pull request head into pr/")
    assert "refs/pull/$NUMBER/head" in fetch["run"] and fetch["env"]["NUMBER"] == "${{ steps.pin.outputs.number }}"
    seen = []
    for job, spec in _load(RUN_WORKFLOW)["jobs"].items():
        for step in spec.get("steps", []):
            if not str(step.get("uses", "")).startswith("actions/checkout@"):
                continue
            ref, path = str(step["with"].get("ref", "")), step["with"]["path"]
            seen.append((job, path))
            assert "github.event" not in ref, f"{job}: {path}"
            if path == "pr":
                assert ref == "${{ inputs.fork && format('refs/pull/{0}/head', inputs.number) || inputs.head_sha }}"
            else:
                assert path == "gate" and ref in ("", "${{ inputs.gate_ref }}")
    assert ("review", "pr") in seen


def test_the_pinned_head_is_checked_before_the_symlinks_go_and_the_model_runs():
    for steps, guard in (
        (_fork_steps("pin-select"), "steps.pin.outputs.proceed == 'true'"),
        (_run_steps("review"), "steps.secret.outputs.present == 'true'"),
    ):
        names = [s.get("name") for s in steps]
        assert names.index("The head checkout is the pinned commit") < names.index(
            "Remove symlinks from the pull request checkout"
        )
        check = steps[names.index("The head checkout is the pinned commit")]
        assert check["if"] == guard
        assert 'git -C pr rev-parse HEAD)" = "$HEAD"' in check["run"]


def test_the_fork_select_step_runs_from_the_base_copy_in_the_head_checkout():
    step = next(s for s in _fork_steps("pin-select") if s.get("id") == "select")

    assert step["working-directory"] == "pr"
    assert 'python3 -I "$GITHUB_WORKSPACE/trusted/scripts/ai_review.py" fork-select' in step["run"]
    assert "--event" not in step["run"]


def test_the_comment_text_reaches_the_pin_step_only_through_the_environment():
    step = next(s for s in _fork_steps("pin-select") if s.get("id") == "pin")

    assert "${{" not in step["run"]
    assert step["env"]["BODY"] == "${{ github.event.comment.body }}"
    assert step["env"]["COMMENT_AT"] == "${{ github.event.comment.created_at }}"
    assert 'python3 -I "$GITHUB_WORKSPACE/trusted/scripts/ai_review.py" pin' in step["run"]


def test_the_pin_compares_the_comment_time_with_the_newest_ai_review_run_for_the_head():
    step = next(s for s in _fork_steps("pin-select") if s.get("id") == "pin")

    assert '--comment-created-at "$COMMENT_AT"' in step["run"]
    assert '--runs-json "$RUNNER_TEMP/runs.json"' in step["run"]
    assert "actions/workflows/ai-review.yml/runs?head_sha=$head&event=pull_request" in step["run"]
    assert "^[0-9a-f]{40}$" in step["run"], "the head is checked before it goes into the URL"


def _fake_gh(tmp_path: Path, pr_now: dict | None) -> tuple[Path, Path, Path]:
    """A `gh` that answers the pull request read from `pr_now`, logs every other call and keeps comment bodies."""
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir(exist_ok=True)
    log, posted = tmp_path / "gh.log", tmp_path / "posted.md"
    (tmp_path / "pr-now.json").write_text(json.dumps(pr_now or {}))
    gh = fake_bin / "gh"
    gh.write_text(
        "#!/bin/sh\n"
        'case "$*" in\n'
        '  "api repos/o/r/pulls/7") cat "$FAKE_PR" ;;\n'
        '  "api repos/o/r/issues/7/comments --paginate"*) ;;\n'
        '  "pr comment"*) printf "%s\\n" "$*" >> "$FAKE_LOG"; for last; do :; done; if [ -f "$last" ]; then cat "$last"; else printf "%s" "$last"; fi > "$FAKE_POSTED" ;;\n'
        '  *check-runs*) [ -n "$FAKE_FAIL_CHECK" ] && exit 1; printf "%s\\n" "$*" >> "$FAKE_LOG" ;;\n'
        '  *) printf "%s\\n" "$*" >> "$FAKE_LOG" ;;\n'
        "esac\n"
    )
    gh.chmod(0o755)
    return fake_bin, log, posted


def _run_step(step: dict, tmp_path: Path, pr_now: dict | None = None, **env: str):
    """Run one workflow step's bash in a workspace with the gate script, a report folder and a fake `gh`."""
    fake_bin, log, posted = _fake_gh(tmp_path, pr_now)
    workspace = tmp_path / "ws"
    (workspace / "gate" / "scripts").mkdir(parents=True, exist_ok=True)
    link = workspace / "gate" / "scripts" / "ai_review.py"
    if not link.exists():
        link.symlink_to(ROOT / "scripts" / "ai_review.py")
    report = workspace / "ai-review-report"
    report.mkdir(exist_ok=True)
    (report / "summary.1.md").write_text("## ai-review passed\n")
    (report / "comment.1.md").write_text("<!-- ai-review -->\n## ai-review passed\n")
    temp = tmp_path / "tmp"
    temp.mkdir(exist_ok=True)
    out = tmp_path / "out"
    out.touch()
    done = subprocess.run(
        ["bash", "-c", step["run"]],
        cwd=workspace,
        env={
            **os.environ,
            "PATH": f"{fake_bin}:{os.environ['PATH']}",
            "FAKE_PR": str(tmp_path / "pr-now.json"),
            "FAKE_LOG": str(log),
            "FAKE_POSTED": str(posted),
            "GITHUB_WORKSPACE": str(workspace),
            "RUNNER_TEMP": str(temp),
            "GITHUB_OUTPUT": str(out),
            "REPO": "o/r",
            "ATTEMPT": "1",
            "GH_TOKEN": "x",
            **env,
        },
        capture_output=True,
        text=True,
    )
    return done, out, log, posted


def _report_step(step_id_or_name: str) -> dict:
    (step,) = [s for s in _fork_steps("report") if step_id_or_name in (s.get("id"), s.get("name"))]
    return step


RECORD = "Record the required check on the reviewed commit"
COMMENT = "Comment on the pull request"
PINNED = "a" * 40


def test_the_check_is_written_after_the_head_check_and_only_when_it_passed():
    steps = _fork_steps("report")
    head, record = _report_step("head"), _report_step(RECORD)

    assert steps.index(head) < steps.index(record) < steps.index(_report_step(COMMENT))
    assert record["id"] == "record"
    assert record["if"] == "steps.head.outputs.ok == 'true'"
    assert record["env"]["HEAD_SHA"] == "${{ needs.pin-select.outputs.head_sha }}"
    assert record["env"]["BASE_REF"] == "${{ needs.pin-select.outputs.base_ref }}"
    assert record["env"]["CODE"] == "${{ needs.review.outputs.code }}"
    assert "${{" not in record["run"]
    assert 'name="ai-review ($BASE_REF)"' in record["run"]
    assert 'head_sha="$HEAD_SHA"' in record["run"]
    assert len(re.findall(r"check-runs", record["run"])) == 1
    assert "model" not in record["run"].lower()


def test_the_report_job_reads_only_this_commits_report_and_has_no_aggregate_of_its_own():
    download = next(s for s in _fork_steps("report") if str(s.get("uses", "")).startswith("actions/download-artifact@"))
    gate = next(s for s in _fork_steps("report") if str(s.get("uses", "")).startswith("actions/checkout@"))

    assert download["with"]["pattern"] == "ai-review-report-${{ needs.pin-select.outputs.head_sha }}-*"
    assert "ref" not in gate["with"] and gate["with"]["path"] == "gate"
    assert all(s.get("id") != "aggregate" for s in _fork_steps("report"))


def _pr_now(head=PINNED, base_ref="dev", state="open", draft=False, base_sha="b" * 40) -> dict:
    return {
        "state": state,
        "draft": draft,
        "head": {"sha": head},
        "base": {"ref": base_ref, "sha": base_sha},
    }


def _head_env() -> dict[str, str]:
    return {"NUMBER": "7", "HEAD": PINNED, "BASE_REF": "dev"}


def test_an_unchanged_pull_request_lets_the_check_through_even_when_the_base_branch_advanced(tmp_path):
    done, out, *_ = _run_step(_report_step("head"), tmp_path, _pr_now(base_sha="f" * 40), **_head_env())

    assert done.returncode == 0, done.stderr
    assert out.read_text().splitlines() == ["ok=true"]


@pytest.mark.parametrize(
    "now",
    [_pr_now(head="b" * 40), _pr_now(base_ref="main"), _pr_now(state="closed"), _pr_now(draft=True)],
    ids=["head-moved", "base-branch-changed", "closed", "became-a-draft"],
)
def test_a_pull_request_that_changed_gets_no_check_and_a_comment_again_message(now, tmp_path):
    done, out, log, _ = _run_step(_report_step("head"), tmp_path, now, **_head_env())

    assert done.returncode == 0, done.stderr
    assert out.read_text().splitlines() == ["ok=false"]
    moved = (tmp_path / "tmp" / "ai-review" / "moved.1.md").read_text()
    assert moved.startswith("<!-- ai-review -->\n")
    assert "comment again" in moved


def test_the_check_run_is_posted_once_on_the_pinned_commit_with_the_base_branch_in_its_name(tmp_path):
    env = {"HEAD_SHA": PINNED, "BASE_REF": "dev", "CODE": "0"}

    done, _, log, _ = _run_step(_report_step(RECORD), tmp_path, **env)

    assert done.returncode == 0, done.stderr
    (call,) = log.read_text().splitlines()
    assert call.startswith("api -X POST repos/o/r/check-runs ")
    assert "name=ai-review (dev)" in call
    assert f"head_sha={PINNED}" in call
    assert "status=completed" in call and "conclusion=success" in call
    assert "output[title]=ai-review passed" in call
    assert "output[summary]=## ai-review passed" in call


@pytest.mark.parametrize("code", ["1", "2", "", "abc", "0; true", "00"])
def test_only_an_aggregate_exit_code_of_exactly_zero_makes_the_check_pass(code, tmp_path):
    env = {"HEAD_SHA": PINNED, "BASE_REF": "dev", "CODE": code}

    _, _, log, _ = _run_step(_report_step(RECORD), tmp_path, **env)

    call = log.read_text()
    assert "conclusion=failure" in call
    assert "output[title]=ai-review failed" in call


def _comment_env(head_ok="true", recorded="success") -> dict[str, str]:
    return {"NUMBER": "7", "HEAD_OK": head_ok, "RECORDED": recorded}


def test_the_reviews_comment_is_posted_only_after_the_check_was_written(tmp_path):
    done, _, log, posted = _run_step(_report_step(COMMENT), tmp_path, **_comment_env())

    assert done.returncode == 0, done.stderr
    assert "## ai-review passed" in posted.read_text()
    assert "not recorded" not in posted.read_text()


@pytest.mark.parametrize("recorded", ["failure", "skipped", "cancelled", ""])
def test_when_the_check_could_not_be_written_the_comment_says_so_and_never_claims_a_pass(recorded, tmp_path):
    done, _, log, posted = _run_step(_report_step(COMMENT), tmp_path, **_comment_env(recorded=recorded))

    assert done.returncode == 0, done.stderr
    text = posted.read_text()
    assert text.startswith("<!-- ai-review -->\n## ai-review not recorded")
    assert "passed" not in text
    assert "couldn't be written" in text and "Comment `@claude review` again." in text


def test_a_moved_pull_request_gets_the_comment_again_message_not_the_reviews_result(tmp_path):
    _run_step(_report_step("head"), tmp_path, _pr_now(head="b" * 40), **_head_env())

    done, _, _, posted = _run_step(_report_step(COMMENT), tmp_path, **_comment_env(head_ok="false", recorded="skipped"))

    assert done.returncode == 0, done.stderr
    assert "comment again" in posted.read_text()
    assert "## ai-review passed" not in posted.read_text()


def test_the_job_fails_unless_the_review_passed_the_pull_request_was_unchanged_and_the_check_was_written():
    step = _fork_steps("report")[-1]
    condition = _normalized(step["if"])

    assert condition == (
        "always() && (needs.review.outputs.code != '0' || steps.head.outputs.ok != 'true' "
        "|| steps.record.outcome != 'success')"
    )
    assert _report_step(COMMENT)["env"]["RECORDED"] == "${{ steps.record.outcome }}"
    assert _report_step(COMMENT)["if"] == "always()"


def test_a_refused_request_gets_the_scripts_fixed_message_as_a_comment_on_the_pull_request(tmp_path):
    job = _fork_jobs()["refuse"]
    condition = _normalized(job["if"])
    step = next(s for s in job["steps"] if "run" in s)

    for part in ("proceed != 'true'", "requested == 'true'", "message != ''"):
        assert part in condition
    assert step["env"]["MESSAGE"] == "${{ needs.pin-select.outputs.message }}"
    assert "${{" not in step["run"]
    done, _, log, _ = _run_step(step, tmp_path, NUMBER="7", MESSAGE="It is closed.")
    assert done.returncode == 0, done.stderr
    assert log.read_text().strip() == "pr comment 7 --repo o/r --body It is closed."


def test_every_workflow_that_holds_a_check_scope_is_this_one():
    holders = [
        path.name
        for path in WORKFLOWS
        if "checks: write" in path.read_text() or '"checks": "write"' in path.read_text()
    ]

    assert holders == [FORK_WORKFLOW]
