"""scripts/merge_low_risk.py: what an agent may merge itself, and everything that waits for the owner."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.tooling

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))
import merge_low_risk  # noqa: E402

ai_review = merge_low_risk.ai_review
PKG = "media_preview_generator"
COMMIT = "a1" * 20


def finding(severity: str) -> dict:
    return {"severity": severity, "file": f"{PKG}/markers/decide.py", "line": 1, "summary": "a problem"}


@pytest.fixture
def review(tmp_path, monkeypatch):
    """Builds the comment ai-review itself writes for some findings, so a change to its wording fails here."""
    monkeypatch.setenv("REVIEW_RESULT", "success")

    def build(
        *findings: dict, commit: str = COMMIT, author: str = "github-actions", mode: str = "review", dropped=None
    ) -> dict:
        results = tmp_path / "results"
        results.mkdir(exist_ok=True)
        output = {"is_error": False, "structured_output": {"findings": list(findings)}, "verification": dropped}
        (results / f"{ai_review.result_stem('code-review', 1)}.1.json").write_text(json.dumps(output))
        reviewers = json.dumps([{"reviewer": "code-review", "slice": 1, "slices": 1}])
        argv = ["aggregate", "--dir", str(results), "--reviewers", reviewers, "--mode", mode, "--gate-files", "[]"]
        argv += ["--select-result", "success", "--head", commit]
        argv += ["--summary", str(tmp_path / "summary.md"), "--comment", str(tmp_path / "comment.md")]
        ai_review.aggregate(ai_review.parser().parse_args(argv))
        return {"author": {"login": author}, "body": (tmp_path / "comment.md").read_text()}

    return build


def pull(comments: list[dict], **changes) -> dict:
    return {
        "state": "OPEN",
        "isDraft": False,
        "isCrossRepository": False,
        "baseRefName": "dev",
        "headRefOid": COMMIT,
        "author": {"login": "stevezau"},
        "mergeStateStatus": "CLEAN",
        "labels": [],
        "comments": comments,
        **changes,
    }


class TestDiffProblems:
    @pytest.mark.parametrize(
        "path",
        [
            "docs/guides.md",
            "docs/guides/previews-readiness.md",
            "docs/images/dashboard.webp",
            "docs/llms-full.txt",
            "README.md",
            f"{PKG}/markers/decide.py",
            f"{PKG}/markers/decide_sources.py",
            f"{PKG}/markers/audio/season_openings.py",
            f"{PKG}/markers/credits/detector_scene.py",
            "tests/markers/test_decide_matrix.py",
            "tests/markers/audio/test_season_gaps.py",
        ],
    )
    def test_low_risk_files_go_in_even_when_they_lose_lines(self, path):
        assert merge_low_risk.diff_problems([(path, 5, 5)], set()) == []

    @pytest.mark.parametrize(
        "path",
        [
            f"{PKG}/processing/generator.py",
            f"{PKG}/worker_groups.py",
            f"{PKG}/web/static/js/dashboard.js",
            f"{PKG}/markers/store_schema.py",
            f"{PKG}/markers/pipeline_publish.py",
            f"{PKG}/markers/publishers/plex_db.py",
            f"{PKG}/markers/share.py",
            f"{PKG}/markers/audio/fingerprint.py",
            f"{PKG}/markers/audio/season_members.py",
            f"{PKG}/markers/credits/frames.py",
            f"{PKG}/markers/credits/textdet_helper.py",
            f"{PKG}/markers/credits/a_new_module.py",
            "tests/conftest.py",
            "tests/markers/audio/conftest.py",
            "tests/helpers/ram_temp.py",
            "docs/AGENTS.md",
            "docs/.claude/settings.json",
            "docs/_layouts/default.html",
            "docs/CNAME",
            "a-new-folder/file.md",
            "ARCHITECTURE.md",
            "SECURITY.md",
            "AGENTS.md",
            ".claude/rules/testing.md",
            ".agents/skills/release/SKILL.md",
            ".github/workflows/ci.yml",
            "scripts/merge_low_risk.py",
            "pyproject.toml",
            "uv.lock",
            "Dockerfile",
        ],
    )
    def test_everything_else_waits_even_beside_a_low_risk_file(self, path):
        (problem,) = merge_low_risk.diff_problems([("docs/faq.md", 1, 0), (path, 1, 0)], set())

        assert path in problem and "faq" not in problem

    @pytest.mark.parametrize("path", ["tests/processing/test_generator.py", "tests/markers/test_plex_db_publisher.py"])
    def test_other_tests_may_grow_but_not_lose_a_line(self, path):
        assert merge_low_risk.diff_problems([(path, 40, 0)], set()) == []
        assert path in merge_low_risk.diff_problems([(path, 40, 1)], set())[0]

    def test_a_link_waits_whatever_its_name(self):
        assert merge_low_risk.diff_problems([("docs/faq.md", 1, 0)], {"docs/faq.md"})

    def test_the_line_limit_leaves_out_what_a_tool_wrote(self):
        most = [("docs/guides.md", 500, 300), ("docs/llms-full.txt", 5000, 5000)]

        assert merge_low_risk.diff_problems(most, set()) == []
        assert "801 lines" in merge_low_risk.diff_problems([*most, ("docs/faq.md", 1, 0)], set())[0]

    def test_an_empty_diff_waits(self):
        assert merge_low_risk.diff_problems([], set())


def test_the_detection_modules_exist_and_none_runs_programs_deletes_or_goes_online():
    risky = re.compile(
        r"\b(?:subprocess|Popen|threading|multiprocessing|shutil|sqlite3|requests|urllib|socket|unlink|rmtree"
        r"|write_text|write_bytes)\b|os\.(?:remove|replace|rename)|open\([^)]*['\"][wax]"
    )
    modules = [
        path for path in (REPO / PKG).rglob("*.py") if merge_low_risk.DETECTION.fullmatch(str(path.relative_to(REPO)))
    ]

    assert len(modules) >= 30
    assert [path.name for path in modules if risky.search(path.read_text())] == []


class TestReviewProblems:
    def test_a_review_with_only_low_findings_is_clean(self, review):
        assert merge_low_risk.review_problems([review(finding("low"))], COMMIT) == []

    @pytest.mark.parametrize("severity", ["med", "high"])
    def test_a_finding_above_low_waits_though_the_check_passed(self, review, severity):
        # A HIGH passes the check only when the second look dropped it.
        dropped = {"1": {"confirmed": False, "reason": "not real"}} if severity == "high" else None
        comment = review(finding("low"), finding(severity), dropped=dropped)

        assert "## ai-review passed" in comment["body"]
        assert "1 HIGH or MED" in merge_low_risk.review_problems([comment], COMMIT)[0]

    def test_a_failed_review_waits(self, review):
        assert "did not pass" in merge_low_risk.review_problems([review(finding("high"))], COMMIT)[0]

    @pytest.mark.parametrize("mode", ["override", "too-large"])
    def test_a_pass_that_no_reviewer_gave_waits(self, review, mode):
        assert merge_low_risk.review_problems([review(mode=mode)], COMMIT)

    def test_a_comment_cut_short_waits(self, review):
        comment = review(*[{**finding("low"), "summary": "x" * 500} for _ in range(300)])

        assert "cut short" in merge_low_risk.review_problems([comment], COMMIT)[0]

    @pytest.mark.parametrize("changes", [{"commit": "b2" * 20}, {"author": "a-stranger"}], ids=str)
    def test_a_review_of_another_push_or_by_someone_else_waits(self, review, changes):
        assert "no result" in merge_low_risk.review_problems([review(**changes)], COMMIT)[0]

    def test_no_review_waits(self):
        assert "no result" in merge_low_risk.review_problems([], COMMIT)[0]


class TestPullProblems:
    def test_a_clean_pull_request_has_none(self):
        assert merge_low_risk.pull_problems(pull([])) == []

    @pytest.mark.parametrize(
        "changes",
        [
            {"state": "MERGED"},
            {"isDraft": True},
            {"isCrossRepository": True},
            {"baseRefName": "main"},
            {"author": {"login": "app/dependabot"}},
            {"mergeStateStatus": "BLOCKED"},
            {"mergeStateStatus": "BEHIND"},
            {"mergeStateStatus": "UNSTABLE"},
            {"mergeStateStatus": "DIRTY"},
            {"labels": [{"name": ai_review.OVERRIDE_LABEL.upper()}]},
        ],
        ids=str,
    )
    def test_anything_else_waits(self, changes):
        assert len(merge_low_risk.pull_problems(pull([], **changes))) == 1


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


class TestMain:
    """Real git on a small repo; only `gh` is faked."""

    @pytest.fixture
    def checkout(self, tmp_path, monkeypatch, review):
        origin = tmp_path / "origin"
        origin.mkdir()
        git(origin, "init", "-q", "-b", "dev")
        git(origin, "config", "user.email", "t@example.com")
        git(origin, "config", "user.name", "t")
        for name in (*merge_low_risk.RULE_FILES, "docs/faq.md"):
            (origin / name).parent.mkdir(parents=True, exist_ok=True)
            (origin / name).write_text("before\n")
        git(origin, "add", ".")
        git(origin, "commit", "-qm", "base")
        root = tmp_path / "checkout"
        subprocess.run(["git", "clone", "-q", str(origin), str(root)], check=True)
        git(origin, "switch", "-qc", "change")
        (origin / "docs/faq.md").write_text("after\n")
        self.gh_calls: list[tuple[str, ...]] = []
        self.origin = origin
        real_run = merge_low_risk.run

        def run(*command: str) -> str:
            if command[0] != "gh":
                return real_run(*command)
            self.gh_calls.append(command)
            head = git(origin, "rev-parse", "change")
            return json.dumps(pull([review(commit=head)], headRefOid=head)) if command[2] == "view" else ""

        monkeypatch.setattr(merge_low_risk, "run", run)
        monkeypatch.setattr(merge_low_risk, "ROOT", root)
        monkeypatch.chdir(root)
        return root

    def commit(self) -> str:
        git(self.origin, "add", ".")
        git(self.origin, "commit", "-qm", "change")
        return git(self.origin, "rev-parse", "HEAD")

    def merges(self) -> list[tuple[str, ...]]:
        return [call for call in self.gh_calls if call[2] == "merge"]

    def test_a_low_risk_pull_request_is_merged_at_the_commit_that_was_checked(self, checkout):
        head = self.commit()

        assert merge_low_risk.main(["7"]) == 0

        (merge,) = self.merges()
        assert merge == (
            *("gh", "pr", "merge", "7", "-R", "stevezau/media_preview_generator"),
            *("--merge", "--match-head-commit", head),
        )

    def test_check_merges_nothing(self, checkout, capsys):
        self.commit()

        assert merge_low_risk.main(["7", "--check"]) == 0
        assert "ready to merge" in capsys.readouterr().out
        assert self.merges() == []

    def test_a_doc_turned_into_a_link_waits(self, checkout, capsys):
        (self.origin / "docs/faq.md").unlink()
        (self.origin / "docs/faq.md").symlink_to("/etc/hostname")
        self.commit()

        assert merge_low_risk.main(["7"]) == 1
        assert "docs/faq.md" in capsys.readouterr().out
        assert self.merges() == []

    @pytest.mark.parametrize("rule_file", merge_low_risk.RULE_FILES)
    def test_a_checkout_with_its_own_rules_merges_nothing(self, checkout, capsys, rule_file):
        self.commit()
        (checkout / rule_file).write_text("looser\n")

        assert merge_low_risk.main(["7"]) == 1
        assert "differ from origin/dev" in capsys.readouterr().out
        assert self.merges() == []

    @pytest.mark.parametrize(
        "error",
        [
            subprocess.CalledProcessError(1, ["gh"], stderr="no such pull request"),
            subprocess.TimeoutExpired(["gh"], 120),
            FileNotFoundError("gh"),
        ],
        ids=["gh failed", "gh hung", "gh missing"],
    )
    def test_a_command_that_fails_waits_for_the_owner(self, checkout, monkeypatch, capsys, error):
        def fail(*_command):
            raise error

        monkeypatch.setattr(merge_low_risk, "run", fail)

        assert merge_low_risk.main(["7"]) == 1
        assert "waits for the owner" in capsys.readouterr().out
