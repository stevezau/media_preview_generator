"""scripts/ai_review.py: reviewer selection, prompt building and the fail-closed aggregate."""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "ai_review.py"
SPEC = importlib.util.spec_from_file_location("ai_review", SCRIPT)
ai_review = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ai_review)

PKG = "media_preview_generator"


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path, monkeypatch) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q", "-b", "dev")
    git(root, "config", "user.email", "t@example.com")
    git(root, "config", "user.name", "t")
    (root / "README.md").write_text("base\n")
    git(root, "add", ".")
    git(root, "commit", "-qm", "base")
    monkeypatch.chdir(root)
    return root


def commit_files(repo: Path, **files: str) -> tuple[str, str]:
    """Commit files (path with / written as __) on top of the base; the (base, head) shas."""
    base = git(repo, "rev-parse", "HEAD")
    for name, text in files.items():
        path = repo / name.replace("__", "/")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        git(repo, "add", str(path))
    git(repo, "commit", "-qm", "change")
    return base, git(repo, "rev-parse", "HEAD")


def event_file(
    tmp_path: Path, action="opened", label=None, sender="owner", head_repo="o/r", head_ref="feature"
) -> Path:
    event = {
        "action": action,
        "sender": {"login": sender},
        "pull_request": {"head": {"ref": head_ref, "repo": {"full_name": head_repo}}},
    }
    if label:
        event["label"] = {"name": label}
    path = tmp_path / "event.json"
    path.write_text(json.dumps(event))
    return path


def select(capsys, base, head, event, base_ref="dev", owner="owner", repo="o/r") -> dict[str, object]:
    args = ai_review.parser().parse_args(
        ["select", "--base", base, "--head", head, "--base-ref", base_ref, "--event", str(event)]
        + ["--owner", owner, "--repo", repo]
    )
    assert ai_review.select(args) == 0
    pairs = (line.partition("=") for line in capsys.readouterr().out.splitlines())
    return {key: json.loads(value) if key != "mode" else value for key, _, value in pairs}


class TestSelect:
    def test_a_release_pull_request_gets_only_the_architecture_review(self, repo, tmp_path, capsys):
        base, head = commit_files(repo, **{f"{PKG}__config__x.py": "X = 1\n"})

        result = select(capsys, base, head, event_file(tmp_path, head_ref="dev"), base_ref="main")

        assert result["reviewers"] == ["architecture-review"]
        assert result["mode"] == "review"

    def test_a_release_pull_request_is_exempt_from_the_gate_files_rule(self, repo, tmp_path, capsys):
        base, head = commit_files(repo, **{".claude__settings.json": "{}\n"})

        result = select(capsys, base, head, event_file(tmp_path, head_ref="dev"), base_ref="main")

        assert result["gate_files"] == []

    @pytest.mark.parametrize(("head_ref", "head_repo"), [("feature", "o/r"), ("dev", "fork/r")])
    def test_any_other_pull_request_into_main_is_a_normal_review(self, repo, tmp_path, capsys, head_ref, head_repo):
        base, head = commit_files(repo, **{f"{PKG}__config__x.py": "X = 1\n", ".claude__settings.json": "{}\n"})

        result = select(
            capsys, base, head, event_file(tmp_path, head_ref=head_ref, head_repo=head_repo), base_ref="main"
        )

        assert result["reviewers"] == ["code-review"]
        assert result["gate_files"] == [".claude/settings.json"]

    def test_a_normal_pull_request_uses_the_stop_gate_rules(self, repo, tmp_path, capsys):
        base, head = commit_files(
            repo, **{f"{PKG}__output__x.py": "X = 1\n", f"{PKG}__config__y.py": "Y = 1\n", "docs__a.md": "words\n"}
        )

        result = select(capsys, base, head, event_file(tmp_path))

        assert result["reviewers"] == ["code-review", "safety-review", "docs-review", "architecture-review"]
        assert result["gate_files"] == []

    def test_the_owner_adding_the_label_overrides(self, repo, tmp_path, capsys):
        base, head = commit_files(repo, **{f"{PKG}__config__x.py": "X = 1\n"})
        event = event_file(tmp_path, action="labeled", label="ai-review-override", sender="Owner")

        assert select(capsys, base, head, event)["mode"] == "override"

    @pytest.mark.parametrize(
        ("action", "label", "sender"),
        [
            ("labeled", "ai-review-override", "stranger"),
            ("labeled", "bug", "owner"),
            ("synchronize", "ai-review-override", "owner"),
        ],
    )
    def test_anything_else_is_a_review(self, repo, tmp_path, capsys, action, label, sender):
        base, head = commit_files(repo, **{f"{PKG}__config__x.py": "X = 1\n"})

        result = select(capsys, base, head, event_file(tmp_path, action=action, label=label, sender=sender))

        assert result["mode"] == "review"

    def test_a_fork_that_needs_reviewers_is_blocked(self, repo, tmp_path, capsys):
        base, head = commit_files(repo, **{f"{PKG}__config__x.py": "X = 1\n"})

        assert select(capsys, base, head, event_file(tmp_path, head_repo="fork/r"))["mode"] == "blocked-fork"

    def test_a_fork_that_needs_no_reviewers_is_a_review(self, repo, tmp_path, capsys):
        base, head = commit_files(repo, **{"notes.txt": "words\n"})

        result = select(capsys, base, head, event_file(tmp_path, head_repo="fork/r"))

        assert result["reviewers"] == []
        assert result["mode"] == "review"

    def test_changes_to_the_gate_are_listed(self, repo, tmp_path, capsys):
        base, head = commit_files(
            repo,
            **{
                ".github__workflows__ai-review.yml": "on: x\n",
                ".github__workflows__second.yml": "on: x\n",
                ".github__issue-bot__package-lock.json": "{}\n",
                ".claude__agents__code-review.md": "x\n",
                ".claude__hooks___hooklib.py": "X = 1\n",
                ".claude__hooks__stop_gate.py": "X = 1\n",
                ".claude__settings.json": "{}\n",
                "scripts__ai_review.py": "X = 1\n",
                "scripts__other.py": "X = 1\n",
                ".github__dependabot.yml": "x\n",
            },
        )

        result = select(capsys, base, head, event_file(tmp_path))

        assert sorted(result["gate_files"]) == [
            ".claude/agents/code-review.md",
            ".claude/hooks/_hooklib.py",
            ".claude/hooks/stop_gate.py",
            ".claude/settings.json",
            ".github/issue-bot/package-lock.json",
            ".github/workflows/ai-review.yml",
            ".github/workflows/second.yml",
            "scripts/ai_review.py",
        ]


class TestPrompt:
    def test_it_writes_the_files_and_strips_the_frontmatter(self, repo, tmp_path, capsys):
        base, head = commit_files(repo, **{f"{PKG}__config__x.py": "X = 1\n"})
        out = tmp_path / "out"
        args = ai_review.parser().parse_args(
            ["prompt", "--agent", "architecture-review", "--base", base, "--head", head, "--pr", "7"]
            + ["--base-ref", "dev", "--out", str(out)]
        )

        assert ai_review.prompt(args) == 0

        assert capsys.readouterr().out.strip() == "model=sonnet"
        text = (out / "prompt.txt").read_text()
        assert f"pull request #7, base dev@{base}, head {head}" in text
        assert "only Read, Grep and Glob" in text
        assert "# Architecture review" in text
        assert "tools:" not in text
        assert f"{PKG}/config/x.py" in (out / "diff.patch").read_text()
        assert (out / "files.txt").read_text().split() == [f"{PKG}/config/x.py"]
        assert json.loads((out / "schema.json").read_text()) == ai_review.SCHEMA

    def test_an_agent_without_a_model_is_refused(self, repo, tmp_path, monkeypatch):
        agents = tmp_path / "root" / ".claude" / "agents"
        agents.mkdir(parents=True)
        (agents / "no-model.md").write_text("---\nname: no-model\n---\nbody\n")
        monkeypatch.setattr(ai_review, "ROOT", tmp_path / "root")
        args = ai_review.parser().parse_args(
            ["prompt", "--agent", "no-model", "--base", "a", "--head", "b", "--pr", "1", "--out", str(tmp_path / "o")]
        )

        with pytest.raises(SystemExit):
            ai_review.prompt(args)

    def test_an_agent_name_with_a_path_is_refused(self, repo, tmp_path):
        args = ai_review.parser().parse_args(
            ["prompt", "--agent", "../x", "--base", "a", "--head", "b", "--pr", "1", "--out", str(tmp_path)]
        )

        with pytest.raises(SystemExit):
            ai_review.prompt(args)


GOOD = {"severity": "med", "file": "a.py", "line": 3, "summary": "twice"}


def write_result(directory: Path, reviewer: str, **overrides) -> None:
    result = {
        "is_error": False,
        "num_turns": 7,
        "total_cost_usd": 0.1234,
        "usage": {"input_tokens": 11, "output_tokens": 22, "cache_read_input_tokens": 33},
        "structured_output": {"findings": []},
    }
    result.update(overrides)
    folder = directory / f"ai-review-{reviewer}"
    folder.mkdir(parents=True)
    (folder / "result.json").write_text(json.dumps(result))


class TestAggregate:
    def run(
        self,
        tmp_path,
        capsys,
        reviewers=("code-review",),
        mode="review",
        gate=(),
        select_result="success",
        head="0123456789abcdef",
    ):
        argv = [
            "aggregate",
            *("--dir", str(tmp_path / "results")),
            *("--reviewers", json.dumps(list(reviewers))),
            *("--mode", mode),
            *("--gate-files", json.dumps(list(gate))),
            *("--select-result", select_result),
            *("--head", head),
            *("--summary", str(tmp_path / "summary.md")),
            *("--comment", str(tmp_path / "comment.md")),
        ]
        code = ai_review.aggregate(ai_review.parser().parse_args(argv))
        return code, capsys.readouterr().out

    def test_no_reviewers_passes(self, tmp_path, capsys):
        code, _ = self.run(tmp_path, capsys, reviewers=())

        assert code == 0
        assert (tmp_path / "comment.md").read_text().startswith("<!-- ai-review -->\n")

    def test_only_med_and_low_findings_pass_and_are_listed(self, tmp_path, capsys):
        findings = [GOOD, {**GOOD, "severity": "low", "line": None, "summary": "note <b>@owner [x](u) & `c`\nnext"}]
        write_result(tmp_path / "results", "code-review", structured_output={"findings": findings})

        code, _ = self.run(tmp_path, capsys)

        assert code == 0
        summary = (tmp_path / "summary.md").read_text()
        assert "| code-review | 0 | 1 | 1 | 7 | 11 | 22 | 33 | $0.12 |" in summary
        assert "twice" in summary
        assert "note \\<b\\>\\@owner \\[x\\](u) \\& \\`c\\` next" in summary
        assert "Cost is the CLI's estimate." in summary

    def test_a_high_finding_fails(self, tmp_path, capsys):
        write_result(
            tmp_path / "results", "code-review", structured_output={"findings": [{**GOOD, "severity": "high"}]}
        )

        assert self.run(tmp_path, capsys)[0] == 1

    def test_a_missing_result_fails_naming_the_reviewer(self, tmp_path, capsys):
        (tmp_path / "results").mkdir()

        code, _ = self.run(tmp_path, capsys, reviewers=("code-review", "safety-review"))

        assert code == 1
        comment = (tmp_path / "comment.md").read_text()
        assert "code-review: no valid result, so the check fails." in comment
        assert "safety-review: no valid result, so the check fails." in comment

    def test_a_failed_select_job_says_so(self, tmp_path, capsys):
        self.run(tmp_path, capsys, select_result="failure")

        assert "The select job did not succeed (failure), so the check fails." in (tmp_path / "comment.md").read_text()

    @pytest.mark.parametrize("field", ["reviewers", "gate"])
    @pytest.mark.parametrize("bad", ["{not json", '"code-review"', "[1]"])
    def test_a_malformed_list_fails_with_a_comment(self, tmp_path, capsys, field, bad):
        argv = [
            "aggregate",
            *("--dir", str(tmp_path)),
            *("--reviewers", bad if field == "reviewers" else "[]"),
            *("--mode", "review"),
            *("--gate-files", bad if field == "gate" else "[]"),
            *("--select-result", "success"),
            *("--head", "0123456"),
            *("--summary", str(tmp_path / "summary.md")),
            *("--comment", str(tmp_path / "comment.md")),
        ]

        assert ai_review.aggregate(ai_review.parser().parse_args(argv)) == 1
        assert "not valid JSON" in (tmp_path / "comment.md").read_text()

    def test_a_reviewer_name_that_is_a_path_fails(self, tmp_path, capsys):
        code, _ = self.run(tmp_path, capsys, reviewers=("../x",))

        assert code == 1
        assert "not valid JSON" in (tmp_path / "comment.md").read_text()

    def test_values_from_a_result_file_are_validated_and_escaped(self, tmp_path, capsys):
        write_result(
            tmp_path / "results",
            "code-review",
            num_turns="<b>x",
            total_cost_usd="free",
            usage={"input_tokens": "@a", "output_tokens": True, "cache_read_input_tokens": None},
            structured_output={"findings": [{**GOOD, "file": "a|b#c.py", "summary": "x"}]},
        )

        self.run(tmp_path, capsys)

        summary = (tmp_path / "summary.md").read_text()
        assert "| code-review | 0 | 1 | 0 | ? | ? | ? | ? | ? |" in summary
        assert "a\\|b\\#c.py:3" in summary

    @pytest.mark.parametrize(
        "bad",
        [
            {"is_error": True},
            {"is_error": None},
            {"structured_output": None},
            {"structured_output": {}},
            {"structured_output": {"findings": [{**GOOD, "severity": "critical"}]}},
            {"structured_output": {"findings": [{**GOOD, "extra": 1}]}},
            {"structured_output": {"findings": [{k: v for k, v in GOOD.items() if k != "file"}]}},
            {"structured_output": {"findings": [{**GOOD, "line": "3"}]}},
            {"structured_output": {"findings": [{**GOOD, "line": True}]}},
            {"structured_output": {"findings": "none"}},
        ],
    )
    def test_an_invalid_result_fails(self, tmp_path, capsys, bad):
        write_result(tmp_path / "results", "code-review", **bad)

        assert self.run(tmp_path, capsys)[0] == 1

    def test_an_unreadable_result_fails(self, tmp_path, capsys):
        folder = tmp_path / "results" / "ai-review-code-review"
        folder.mkdir(parents=True)
        (folder / "result.json").write_text("{not json")

        assert self.run(tmp_path, capsys)[0] == 1

    def test_a_failed_select_job_fails_even_with_nothing_to_review(self, tmp_path, capsys):
        assert self.run(tmp_path, capsys, reviewers=(), select_result="failure")[0] == 1

    def test_a_blocked_fork_fails(self, tmp_path, capsys):
        code, _ = self.run(tmp_path, capsys, mode="blocked-fork")

        assert code == 1
        comment = (tmp_path / "comment.md").read_text()
        assert "The owner reviews it by hand and adds `ai-review-override`." in comment

    def test_an_override_passes_with_a_notice(self, tmp_path, capsys):
        code, out = self.run(tmp_path, capsys, mode="override", gate=[".claude/settings.json"])

        assert code == 0
        assert "::notice::ai-review overridden by the owner at commit 0123456" in out
        for name in ("summary.md", "comment.md"):
            text = (tmp_path / name).read_text()
            assert "overridden by the owner at commit 0123456" in text
            assert "Check this is the commit you read." in text

    def test_a_change_to_the_gate_fails_even_when_every_reviewer_is_clean(self, tmp_path, capsys):
        write_result(tmp_path / "results", "code-review")

        code, _ = self.run(tmp_path, capsys, gate=[".claude/settings.json"])

        assert code == 1
        assert "changes the review gate itself" in (tmp_path / "comment.md").read_text()

    def test_an_unknown_mode_fails(self, tmp_path, capsys):
        assert self.run(tmp_path, capsys, mode="")[0] == 1

    def test_the_comment_stays_under_the_limit(self, tmp_path, capsys):
        findings = [{**GOOD, "summary": "x" * 500} for _ in range(300)]
        write_result(tmp_path / "results", "code-review", structured_output={"findings": findings})

        self.run(tmp_path, capsys)

        assert len((tmp_path / "comment.md").read_text()) <= 60_000


class TestWorkflow:
    def test_the_workflow_finds_its_comment_by_the_marker_the_script_writes(self):
        workflow = (SCRIPT.parents[1] / ".github" / "workflows" / "ai-review.yml").read_text()

        assert ai_review.COMMENT_MARKER in workflow

    def test_every_gate_script_step_runs_the_base_copy_in_isolated_mode(self):
        workflow = (SCRIPT.parents[1] / ".github" / "workflows" / "ai-review.yml").read_text()

        assert "python3 scripts/ai_review.py" not in workflow
        assert workflow.count("python3 -I gate/scripts/ai_review.py") == 4

    def test_the_cancelled_run_is_not_a_pass(self):
        workflow = (SCRIPT.parents[1] / ".github" / "workflows" / "ai-review.yml").read_text()

        assert "always() &&" not in workflow.split("  ai-review:")[1].split("steps:")[0]
        assert workflow.count("!cancelled()") == 2
