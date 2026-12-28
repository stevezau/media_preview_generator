"""scripts/merge_low_risk.py: what an agent may merge itself, and everything that waits for the owner."""

from __future__ import annotations

import ast
import json
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.tooling

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))
import merge_low_risk  # noqa: E402

ai_review = merge_low_risk.ai_review
Change = merge_low_risk.Change
PLAIN, NONE = merge_low_risk.PLAIN_FILE, merge_low_risk.NO_FILE
PKG = "media_preview_generator"
COMMIT = "a1" * 20


def finding(severity: str) -> dict:
    return {"severity": severity, "file": f"{PKG}/markers/decide.py", "line": 1, "summary": "a problem"}


@pytest.fixture
def review(tmp_path, monkeypatch):
    """Builds the comment ai-review itself writes for some findings, so a change to its wording fails here."""
    monkeypatch.setenv("REVIEW_RESULT", "success")

    def build(
        *findings: dict, commit: str = COMMIT, author: str = "github-actions[bot]", mode: str = "review", dropped=None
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
        return {"login": author, "body": (tmp_path / "comment.md").read_text()}

    return build


def pull(**changes) -> dict:
    return {
        "state": "OPEN",
        "isDraft": False,
        "isCrossRepository": False,
        "baseRefName": "dev",
        "headRefOid": COMMIT,
        "author": {"login": "stevezau"},
        "mergeStateStatus": "CLEAN",
        "labels": [],
        # The co-author line of an agent's commit comes second.
        "commits": [{"authors": [{"login": "stevezau"}, {"login": "claude"}]}],
        **changes,
    }


def change(path: str, before: str = PLAIN, after: str = PLAIN, lines: int = 1, added: str = "") -> Change:
    return Change(path, before, after, lines, added)


class TestDiffProblems:
    @pytest.mark.parametrize(
        "path",
        [
            "docs/guides.md",
            "docs/guides/previews-readiness.md",
            "docs/llms-full.txt",
            "README.md",
            f"{PKG}/markers/decide.py",
            f"{PKG}/markers/decide_sources.py",
            f"{PKG}/markers/audio/matcher.py",
            f"{PKG}/markers/credits/roll_rule.py",
            "tests/markers/test_decide_matrix.py",
            "tests/markers/audio/test_matcher.py",
            "tests/markers/credits/test_final_scene.py",
        ],
    )
    def test_a_low_risk_file_may_change_but_not_go(self, path):
        assert merge_low_risk.diff_problems([change(path)]) == []
        assert merge_low_risk.diff_problems([change(path, before=NONE)]) == []
        assert merge_low_risk.diff_problems([change(path, after=NONE)])

    @pytest.mark.parametrize(
        "path",
        [
            f"{PKG}/processing/generator.py",
            f"{PKG}/web/job_gate.py",
            f"{PKG}/web/static/js/dashboard.js",
            f"{PKG}/markers/pipeline.py",
            f"{PKG}/markers/pipeline_detectors.py",
            f"{PKG}/markers/store_schema.py",
            f"{PKG}/markers/publishers/plex_db.py",
            f"{PKG}/markers/audio/season.py",
            f"{PKG}/markers/audio/end_picture.py",
            f"{PKG}/markers/credits/detector.py",
            f"{PKG}/markers/credits/frames.py",
            f"{PKG}/markers/decide_a_new_module.py",
            "docs/images/dashboard.webp",
            "docs/AGENTS.md",
            "docs/.claude/settings.json",
            "docs/_layouts/default.html",
            "docs/CNAME",
            "a-new-folder/file.md",
            "ARCHITECTURE.md",
            "DOCKERHUB_README.md",
            "SECURITY.md",
            "AGENTS.md",
            ".claude/rules/testing.md",
            ".agents/skills/release/SKILL.md",
            ".github/workflows/ci.yml",
            "scripts/merge_low_risk.py",
            "tests/conftest.py",
            "tests/helpers/ram_temp.py",
            "tests/markers/audio/conftest.py",
            "pyproject.toml",
            "uv.lock",
            "Dockerfile",
        ],
    )
    @pytest.mark.parametrize("before", ["100644", "000000"], ids=["changed", "new"])
    def test_everything_else_waits_even_beside_a_low_risk_file(self, path, before):
        (problem,) = merge_low_risk.diff_problems([change("docs/faq.md"), change(path, before=before)])

        assert path in problem and "faq" not in problem

    @pytest.mark.parametrize("path", ["tests/output/test_delete_preview.py", "tests/test_merge_low_risk.py"])
    def test_a_new_test_goes_in_but_one_that_is_there_waits(self, path):
        assert merge_low_risk.diff_problems([change(path, before=NONE)]) == []
        assert path in merge_low_risk.diff_problems([change(path)])[0]

    @pytest.mark.parametrize("mode", ["120000", "100755", "160000"], ids=["link", "program", "submodule"])
    def test_a_file_that_is_no_plain_file_waits(self, mode):
        assert merge_low_risk.diff_problems([change("docs/faq.md", after=mode)])
        assert merge_low_risk.diff_problems([change("docs/faq.md", before=mode)])

    @pytest.mark.parametrize(
        "added",
        [
            "<script src=x></script>",
            "text\n<IFRAME src=x>",
            "<img src=x onerror=alert(1)>",
            "[a](javascript:alert(1))",
            "permalink: /setup",
            "redirect_from: /setup",
        ],
    )
    def test_a_page_that_adds_more_than_text_waits(self, added):
        assert merge_low_risk.diff_problems([change("docs/faq.md", added=added)])

    def test_ordinary_page_text_goes_in(self):
        text = 'Run `docker run`.\n\n<details><summary>More</summary>\n![a](images/a.webp){: width="400"}'

        assert merge_low_risk.diff_problems([change("docs/faq.md", added=text)]) == []

    def test_the_line_limit_leaves_out_what_a_tool_wrote(self):
        most = [change("docs/guides.md", lines=800), change("docs/llms-full.txt", lines=9000)]

        assert merge_low_risk.diff_problems(most) == []
        assert "801 lines" in merge_low_risk.diff_problems([*most, change("docs/faq.md")])[0]

    def test_an_empty_diff_waits(self):
        assert merge_low_risk.diff_problems([])


# What a detection module may import. From this app: its fellow detection modules, plain data, and the constants
# and types named.
PURE = {
    *("__future__", "bisect", "collections", "collections.abc", "dataclasses", "difflib", "enum", "functools", "gzip"),
    *("itertools", "loguru", "math", "numpy", "os", "pathlib", "re", "statistics", "string", "typing", "unicodedata"),
    *(f"{PKG}.marker_types", f"{PKG}.markers.speed", f"{PKG}.markers.external_ids"),
}
CONSTANTS = {
    f"{PKG}.markers.audio": {"POINT_S"},
    f"{PKG}.markers.audio.end_picture": {"FRAME_H", "FRAME_W", "Frames"},
    f"{PKG}.markers.credits.frames": {"FRAME_H"},
    f"{PKG}.markers.store_rows": {"DecisionRow"},
}
# What `os`, `pathlib`, `gzip`, `numpy` and the builtins could still do. Reading the word list with gzip is fine.
REACHES_OUT = re.compile(
    r"\bos\.(?!path\.\w)|\bfrom os import|\bimport os as|\bgzip\.(?!open\(\w+, \"rt\")|(?<!gzip\.)\bopen\("
    r"|\b(?:exec|eval|__import__)\(|\blogger\.add\(|\bPath\(.*\)\.replace\("
    r"|\.(?:unlink|rename|rmdir|mkdir|touch|chmod|write_text|write_bytes|symlink_to|savetxt|savez?|tofile)\("
)


def detection_modules() -> list[Path]:
    return [
        path for path in (REPO / PKG).rglob("*.py") if merge_low_risk.DETECTION.fullmatch(str(path.relative_to(REPO)))
    ]


def imports(path: Path) -> set[tuple[str, str]]:
    """(module, name) for every import in the file, wherever it is; the name is "" for a whole module."""
    package = path.relative_to(REPO).parent.parts
    found = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            found |= {(alias.name, "") for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            parents = ".".join(package[: len(package) - node.level + 1]) if node.level else ""
            module = ".".join(part for part in (parents, node.module) if part)
            for alias in node.names:
                is_module = (REPO / module.replace(".", "/") / f"{alias.name}.py").exists()
                found.add((f"{module}.{alias.name}", "") if is_module else (module, alias.name))
    return found


def test_the_detection_modules_reach_no_file_server_or_program():
    modules = detection_modules()
    names = {".".join(path.relative_to(REPO).with_suffix("").parts) for path in modules}

    assert len(modules) == 13, "a module was renamed, or DETECTION changed: a name that matches no file goes unnoticed"
    for path in modules:
        beyond = {
            (module, name)
            for module, name in imports(path)
            if module not in PURE | names and name not in CONSTANTS.get(module, set())
        }
        assert beyond == set(), path.name
        assert REACHES_OUT.search(path.read_text()) is None, path.name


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

    @pytest.mark.parametrize("changes", [{"commit": "b2" * 20}, {"author": "github-actions"}], ids=str)
    def test_a_review_of_another_push_or_by_someone_else_waits(self, review, changes):
        assert "no review" in merge_low_risk.review_problems([review(**changes)], COMMIT)[0]

    def test_no_review_waits(self):
        assert "no review" in merge_low_risk.review_problems([], COMMIT)[0]


class TestPullProblems:
    def test_a_clean_pull_request_has_none(self):
        assert merge_low_risk.pull_problems(pull()) == []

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
            {"commits": [*pull()["commits"], {"authors": [{"login": "a-stranger"}, {"login": "stevezau"}]}]},
            {"commits": [{"authors": [{"login": "stevezau"}, {"login": "a-stranger"}]}]},
            {"labels": [{"name": ai_review.OVERRIDE_LABEL.upper()}]},
        ],
        ids=str,
    )
    def test_anything_else_waits(self, changes):
        assert len(merge_low_risk.pull_problems(pull(**changes))) == 1


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


class TestMain:
    """Real git on a small repo; only `gh` is faked, and it answers only the questions the script should ask."""

    @pytest.fixture
    def github(self, tmp_path, monkeypatch, review):
        """What GitHub holds: change a field, commit to `origin`, then run `main`. `merged` records the merges."""
        origin = tmp_path / "origin"
        origin.mkdir()
        git(origin, "init", "-q", "-b", "dev")
        git(origin, "config", "user.email", "t@example.com")
        git(origin, "config", "user.name", "t")
        for name in (*merge_low_risk.RULE_FILES, "docs/faq.md", "tests/test_there.py"):
            (origin / name).parent.mkdir(parents=True, exist_ok=True)
            (origin / name).write_text("before\n")
        git(origin, "add", ".")
        git(origin, "commit", "-qm", "base")
        root = tmp_path / "checkout"
        subprocess.run(["git", "clone", "-q", str(origin), str(root)], check=True)
        git(origin, "switch", "-qc", "change")
        (origin / "docs/faq.md").write_text("after\n")
        state = SimpleNamespace(
            origin=origin, root=root, pull={}, findings=[], releases=[], runs=[{"status": "completed"}], merged=[]
        )
        real_run = merge_low_risk.run
        repo = ("-R", "stevezau/media_preview_generator")

        def run(*command: str) -> str:
            if command[0] != "gh":
                return real_run(*command)
            head = git(origin, "rev-parse", "change")
            if command[1:3] == ("pr", "merge"):
                state.merged.append(command)
                return ""
            if command[1] == "api":
                assert "repos/stevezau/media_preview_generator/issues/7/comments?per_page=100" in command
                older, newer = review(commit="b2" * 20), review(*state.findings, commit=head)
                return "".join(f"{json.dumps(comment)}\n" for comment in (older, newer))
            answers = {
                ("gh", "pr", "view", "7", *repo, "--json"): pull(headRefOid=head, **state.pull),
                ("gh", "pr", "list", *repo, "--base", "main", "--head", "dev", "--json"): state.releases,
                ("gh", "run", "list", *repo, "--commit", head, "--limit", "100", "--json"): state.runs,
            }
            answer, fields = answers[command[:-1]], command[-1].split(",")
            rows = answer if isinstance(answer, list) else [answer]
            asked = [{field: row[field] for field in fields} for row in rows]
            return json.dumps(asked if isinstance(answer, list) else asked[0])

        monkeypatch.setattr(merge_low_risk, "run", run)
        monkeypatch.setattr(merge_low_risk, "ROOT", root)
        monkeypatch.chdir(root)
        return state

    def commit(self, github) -> str:
        git(github.origin, "add", ".")
        git(github.origin, "commit", "-qm", "change")
        return git(github.origin, "rev-parse", "HEAD")

    def test_a_low_risk_pull_request_is_merged_at_the_commit_that_was_checked(self, github):
        head = self.commit(github)

        assert merge_low_risk.main(["7"]) == 0

        assert github.merged == [
            (
                *("gh", "pr", "merge", "7", "-R", "stevezau/media_preview_generator"),
                *("--merge", "--match-head-commit", head),
            )
        ]

    def test_check_merges_nothing(self, github, capsys):
        self.commit(github)

        assert merge_low_risk.main(["7", "--check"]) == 0
        assert "ready to merge" in capsys.readouterr().out
        assert github.merged == []

    @pytest.mark.parametrize(
        ("state", "reason"),
        [
            ({"pull": {"isDraft": True}}, "it is a draft"),
            ({"findings": [finding("med")]}, "ai-review left 1 HIGH or MED finding(s)"),
            (
                {"releases": [{"number": 9}]},
                "a release pull request is open, and this would join the release",
            ),
            ({"runs": [{"status": "completed"}, {"status": "in_progress"}]}, "checks are still running"),
        ],
        ids=["the pull request", "the review", "a release", "a second review"],
    )
    def test_what_github_says_can_stop_the_merge(self, github, capsys, state, reason):
        self.commit(github)
        vars(github).update(state)

        assert merge_low_risk.main(["7"]) == 1
        assert capsys.readouterr().out == f"#7 waits for the owner: {reason}.\n"
        assert github.merged == []

    def make_a_link(self, origin):
        (origin / "docs/faq.md").unlink()
        (origin / "docs/faq.md").symlink_to("/etc/hostname")

    def skip_a_test(self, origin):
        (origin / "tests/test_there.py").write_text("before\npytestmark = skip\n")

    def add_a_script(self, origin):
        (origin / "docs/faq.md").write_text("before\n<script>x</script>\n")

    def hide_a_script(self, origin):
        # A NUL byte makes git call the page binary, and U+2028 ends a line for str.splitlines() but not for git.
        (origin / "docs/faq.md").write_text("before\n\0\n\u2028<script>x</script>\n")

    @pytest.mark.parametrize(
        ("edit", "path"),
        [
            ("make_a_link", "docs/faq.md"),
            ("skip_a_test", "tests/test_there.py"),
            ("add_a_script", "docs/faq.md"),
            ("hide_a_script", "docs/faq.md"),
        ],
    )
    def test_what_the_diff_holds_can_stop_the_merge(self, github, capsys, edit, path):
        getattr(self, edit)(github.origin)
        self.commit(github)

        assert merge_low_risk.main(["7"]) == 1
        assert capsys.readouterr().out == f"#7 waits for the owner: it changes {path}.\n"
        assert github.merged == []

    @pytest.mark.parametrize("rule_file", merge_low_risk.RULE_FILES)
    def test_a_checkout_with_its_own_rules_merges_nothing(self, github, capsys, rule_file):
        self.commit(github)
        (github.root / rule_file).write_text("looser\n")

        assert merge_low_risk.main(["7"]) == 1
        assert "differ from origin/dev" in capsys.readouterr().out
        assert github.merged == []

    @pytest.mark.parametrize(
        "error",
        [
            subprocess.CalledProcessError(1, ["gh"], stderr="no such pull request"),
            subprocess.TimeoutExpired(["gh"], 120),
            FileNotFoundError("gh"),
            json.JSONDecodeError("not JSON", "", 0),
        ],
        ids=["gh failed", "gh hung", "gh missing", "gh said something else"],
    )
    def test_a_question_that_gets_no_answer_waits_for_the_owner(self, github, monkeypatch, capsys, error):
        def fail(*_command):
            raise error

        monkeypatch.setattr(merge_low_risk, "run", fail)

        assert merge_low_risk.main(["7"]) == 1
        assert "waits for the owner" in capsys.readouterr().out
