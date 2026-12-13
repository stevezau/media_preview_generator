"""The reviewer routing in .claude/hooks/review_paths.py, shared by the ai-review check and `python .claude/hooks/review_paths.py`."""

from __future__ import annotations

import importlib.util
import re
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.tooling

REPO = Path(__file__).resolve().parents[1]
HOOKS = REPO / ".claude" / "hooks"
PKG = "media_preview_generator"


def review_paths_module():
    spec = importlib.util.spec_from_file_location("review_paths_under_test", HOOKS / "review_paths.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestReviewersFor:
    """The pure path rules the stop gate and the ai-review check share."""

    PKG = "media_preview_generator"

    def reviewers(self, *changes):
        return review_paths_module().reviewers_for(list(changes))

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

        assert review_paths_module().parse_numstat(listing) == [("a.py", 3, 1), ("img.png", 0, 0)]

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

        paths = [path for path, _, _ in review_paths_module().parse_numstat(listing)]

        assert paths == [".github/workflows/ü.yml", f"{self.PKG}/x_ü.py"]


def test_safety_paths_cover_library_safety_rule():
    rule = (REPO / ".claude" / "rules" / "library-safety.md").read_text()
    frontmatter = rule.split("---")[1]
    globs = re.findall(r'^\s*-\s*"([^"]+)"', frontmatter, re.MULTILINE)
    globs = [glob for glob in globs if not glob.startswith("tests/")]
    module = review_paths_module()

    assert globs
    for glob in globs:
        prefix = glob.removesuffix("**")
        assert any(prefix.startswith(covered) for covered in module.SAFETY_PATHS), glob


def test_opus_paths_are_a_subset_of_safety_paths():
    module = review_paths_module()

    assert module.OPUS_SAFETY_PATHS
    for path in module.OPUS_SAFETY_PATHS:
        assert path.startswith(module.SAFETY_PATHS), path


def test_safety_review_needs_opus_only_for_the_risky_paths():
    module = review_paths_module()
    pkg = module.PACKAGE

    assert module.safety_review_needs_opus([f"{pkg}/output/x.py"])
    assert module.safety_review_needs_opus([f"{pkg}/config/x.py", "Dockerfile"])
    assert not module.safety_review_needs_opus([f"{pkg}/servers/x.py", f"{pkg}/web/routes/api_jobs.py"])
    assert not module.safety_review_needs_opus([f"{pkg}/markers/publishers/x.py", "docs/a.md"])
    assert not module.safety_review_needs_opus([])


PATH_TUPLES = re.compile(r"^(SAFETY_PATHS|OPUS_SAFETY_PATHS|DOCS_PATHS|ARCH_MAX_LINES)\s*=", re.MULTILINE)


def test_only_review_paths_assigns_the_path_tuples():
    owners = [
        file.relative_to(REPO).as_posix()
        for file in [*(REPO / "scripts").glob("*.py"), *HOOKS.glob("*.py")]
        if PATH_TUPLES.search(file.read_text())
    ]

    assert owners == [".claude/hooks/review_paths.py"]


@pytest.mark.parametrize("name", ["scripts/ai_review.py", ".claude/hooks/stop_gate.py"])
def test_no_other_script_repeats_a_path_from_the_review_path_lists(name):
    module = review_paths_module()
    text = (REPO / name).read_text()

    repeated = [path for path in (*module.SAFETY_PATHS, *module.OPUS_SAFETY_PATHS, *module.DOCS_PATHS) if path in text]
    assert repeated == []
    assert "stop_gate()" not in text


@pytest.mark.parametrize(
    "name",
    [
        "AGENTS.md",
        ".claude/README.md",
        ".agents/skills/deliver-issue/SKILL.md",
        ".agents/skills/review-pr/SKILL.md",
        ".github/workflows/ai-review.yml",
    ],
)
def test_prose_points_at_review_paths(name):
    assert "review_paths.py" in (REPO / name).read_text()


@pytest.mark.parametrize("agent", ["code-review", "safety-review", "docs-review", "architecture-review"])
def test_agent_descriptions_have_no_path_lists(agent):
    text = (REPO / ".claude" / "agents" / f"{agent}.md").read_text()
    description = next(line for line in text.splitlines() if line.startswith("description:"))

    for path in ("output/", "processing/", "servers/", "docs/", "web/templates"):
        assert path not in description, path


class TestCommandLine:
    """`python .claude/hooks/review_paths.py [BASE]` prints the reviewers the branch needs, one per line."""

    @pytest.fixture
    def repo(self, tmp_path: Path) -> Path:
        root = tmp_path / "r"
        root.mkdir()
        for args in (["init", "-q", "-b", "dev"], ["config", "user.email", "t@e.com"], ["config", "user.name", "t"]):
            subprocess.run(["git", *args], cwd=root, check=True)
        (root / "README.md").write_text("base\n")
        subprocess.run(["git", "add", "."], cwd=root, check=True)
        subprocess.run(["git", "commit", "-qm", "base"], cwd=root, check=True)
        subprocess.run(["git", "switch", "-qc", "work"], cwd=root, check=True)
        return root

    def run(self, repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(HOOKS / "review_paths.py"), *args],
            cwd=repo,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def test_a_clean_branch_prints_nothing(self, repo):
        result = self.run(repo, "dev")

        assert (result.returncode, result.stdout) == (0, "")

    def test_committed_modified_and_untracked_changes_all_count(self, repo):
        (repo / PKG / "output").mkdir(parents=True)
        (repo / PKG / "output" / "x.py").write_text("X = 1\n")
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-qm", "c"], cwd=repo, check=True)
        (repo / "README.md").write_text("changed\n")
        (repo / "docs").mkdir()
        (repo / "docs" / "new.md").write_text("words\n")

        result = self.run(repo, "dev")

        assert result.stdout.splitlines() == ["code-review", "safety-review (opus)", "docs-review"]

    def test_safety_review_without_an_opus_path_has_no_suffix(self, repo):
        (repo / PKG / "servers").mkdir(parents=True)
        (repo / PKG / "servers" / "x.py").write_text("X = 1\n")

        result = self.run(repo, "dev")

        assert result.stdout.splitlines() == ["code-review", "safety-review"]

    def test_the_base_defaults_to_origin_dev_and_a_missing_base_fails(self, repo):
        result = self.run(repo)

        assert result.returncode == 1
        assert "origin/dev" in result.stderr
        assert result.stdout == ""
