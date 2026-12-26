"""The reviewer routing in .claude/hooks/review_paths.py, shared by the ai-review check and `python
.claude/hooks/review_paths.py`."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.tooling

REPO = Path(__file__).resolve().parents[1]
HOOKS = REPO / ".claude" / "hooks"


def review_paths_module():
    spec = importlib.util.spec_from_file_location("review_paths_under_test", HOOKS / "review_paths.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


PKG = review_paths_module().PACKAGE


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True)


def _commit(repo: Path, message: str) -> None:
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", message)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A repo with one commit on dev, checked out on a branch of its own."""
    root = tmp_path / "r"
    root.mkdir()
    for args in (["init", "-q", "-b", "dev"], ["config", "user.email", "t@e.com"], ["config", "user.name", "t"]):
        _git(root, *args)
    (root / "README.md").write_text("base\n")
    _commit(root, "base")
    _git(root, "switch", "-qc", "work")
    return root


class TestReviewersFor:
    """The pure path rules the stop gate and the ai-review check share."""

    def reviewers(self, *changes):
        return review_paths_module().reviewers_for(list(changes))

    def test_a_small_change_in_one_area_needs_no_architecture_review(self):
        assert self.reviewers((f"{PKG}/config/x.py", 10, 2)) == ["code-review"]

    def test_two_areas_need_the_architecture_review(self):
        result = self.reviewers((f"{PKG}/config/x.py", 1, 0), (f"{PKG}/web/y.py", 1, 0))

        assert result == ["code-review", "architecture-review"]

    def test_a_top_level_module_is_an_area(self):
        result = self.reviewers((f"{PKG}/config/x.py", 1, 0), (f"{PKG}/plex_client.py", 1, 0))

        assert "architecture-review" in result

    def test_init_and_main_are_not_areas(self):
        result = self.reviewers((f"{PKG}/config/x.py", 1, 0), (f"{PKG}/__init__.py", 1, 0))

        assert "architecture-review" not in result

    def test_more_than_400_package_lines_in_one_area_need_it(self):
        assert "architecture-review" in self.reviewers((f"{PKG}/config/x.py", 300, 101))
        assert "architecture-review" not in self.reviewers((f"{PKG}/config/x.py", 300, 100))

    @pytest.mark.parametrize("path", ["tests/test_x.py", "docs/guide.md", "package-lock.json", "CHANGELOG.md"])
    def test_lines_outside_the_package_do_not_count(self, path):
        assert "architecture-review" not in self.reviewers((path, 1000, 0))

    @pytest.mark.parametrize(
        "path",
        [
            "scripts/run.sh",
            "plugins/jellyfin/Plugin.cs",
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

    @pytest.mark.parametrize("path", ["nodes/README.md", "plugins/emby/readme.MD", "docs/guide.md"])
    def test_a_readme_in_any_folder_and_docs_markdown_need_no_code_review(self, path):
        assert "code-review" not in self.reviewers((path, 1, 0))

    def test_the_order_is_code_safety_docs_architecture(self):
        result = self.reviewers((f"{PKG}/output/x.py", 1, 0), (f"{PKG}/config/y.py", 1, 0), ("docs/a.md", 1, 0))

        assert result == ["code-review", "safety-review", "docs-review", "architecture-review"]

    def test_numstat_rows_without_a_path_are_skipped_and_binary_rows_count_as_zero(self):
        listing = "3\t1\ta.py\0-\t-\timg.png\x005\t5\t\0"

        assert review_paths_module().parse_numstat(listing) == [("a.py", 3, 1), ("img.png", 0, 0)]

    def test_a_file_name_git_would_quote_is_read_as_it_is(self, repo):
        (repo / ".github" / "workflows").mkdir(parents=True)
        (repo / PKG).mkdir()
        (repo / ".github" / "workflows" / "ü.yml").write_text("on: x\n")
        (repo / PKG / "x_ü.py").write_text("X = 1\n")
        _commit(repo, "change")
        listing = subprocess.run(
            ["git", "diff", "--numstat", "-z", "--no-renames", "HEAD~1"], cwd=repo, check=True, capture_output=True
        ).stdout.decode()

        paths = [path for path, _, _ in review_paths_module().parse_numstat(listing)]

        assert paths == [".github/workflows/ü.yml", f"{PKG}/x_ü.py"]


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


def test_docs_review_covers_the_user_text_writing_rule():
    rule = (REPO / ".claude" / "rules" / "writing.md").read_text(encoding="utf-8")
    globs = re.findall(r'^\s*-\s*"([^"]+)"', rule.split("---")[1], re.MULTILINE)
    # The package's text is Python, templates and scripts; DOCS_PATHS routes only its templates and static files.
    files = [glob.replace("**", "x").replace("*", "x") for glob in globs if not glob.startswith(f"{PKG}/")]
    module = review_paths_module()

    assert files
    assert [path for path in files if "docs-review" not in module.reviewers_for([(path, 1, 0)])] == []


def test_opus_paths_are_a_subset_of_safety_paths():
    module = review_paths_module()

    assert module.OPUS_SAFETY_PATHS
    for path in module.OPUS_SAFETY_PATHS:
        assert path.startswith(module.SAFETY_PATHS), path


def test_safety_review_needs_opus_only_for_the_risky_paths():
    module = review_paths_module()

    assert module.safety_review_needs_opus([f"{PKG}/output/x.py"])
    assert module.safety_review_needs_opus([f"{PKG}/config/x.py", "Dockerfile"])
    assert not module.safety_review_needs_opus([f"{PKG}/servers/x.py", f"{PKG}/web/routes/api_jobs.py"])
    assert not module.safety_review_needs_opus([f"{PKG}/markers/publishers/x.py", "docs/a.md"])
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

    # The whole string: naming one file under a listed folder is no routing rule.
    paths = (*module.SAFETY_PATHS, *module.OPUS_SAFETY_PATHS, *module.DOCS_PATHS)
    repeated = [path for path in paths if f'"{path}"' in text]
    assert repeated == []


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

    def run(self, repo: Path, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(HOOKS / "review_paths.py"), *args],
            cwd=repo,
            capture_output=True,
            text=True,
            timeout=60,
            env=env,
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


class TestHiddenLinesStillCount:
    """A change over ARCH_MAX_LINES package lines asks for the architecture review however the lines are hidden."""

    BIG = "X = 1\n" * 500

    def reviewers(self, repo: Path, env: dict[str, str] | None = None) -> list[str]:
        result = TestCommandLine().run(repo, "dev", env=env)
        assert result.returncode == 0, result.stderr
        return result.stdout.splitlines()

    def write(self, repo: Path, name: str, content: bytes) -> None:
        path = repo / PKG / "config" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)

    def test_a_diff_attribute_the_branch_adds_cannot_hide_its_code(self, repo):
        (repo / ".gitattributes").write_text("*.py -diff\n")
        self.write(repo, "big.py", self.BIG.encode())
        _commit(repo, "hidden")

        assert "architecture-review" in self.reviewers(repo)

    @pytest.mark.parametrize(
        ("name", "content"),
        [("a.js", b"// a\0b\n" + b"X;\n" * 500), ("b.js", ("y;\n" * 500).encode("utf-16"))],
        ids=["nul-byte", "utf-16"],
    )
    def test_a_file_git_calls_binary_counts_its_lines(self, repo, name, content):
        self.write(repo, name, content)
        _commit(repo, "binary")

        assert "architecture-review" in self.reviewers(repo)

    def test_an_untracked_package_file_counts_its_lines(self, repo):
        self.write(repo, "big.py", self.BIG.encode())

        assert "architecture-review" in self.reviewers(repo)

    def test_git_without_attr_source_still_prints_the_list(self, repo, tmp_path):
        real = shutil.which("git")
        fake = tmp_path / "fakebin"
        fake.mkdir()
        shim = fake / "git"
        shim.write_text(f'#!/bin/sh\ncase "$1" in --attr-source*) exit 129;; esac\nexec {real} "$@"\n')
        shim.chmod(0o755)
        self.write(repo, "x.py", self.BIG.encode())
        _commit(repo, "change")

        needed = self.reviewers(repo, env={**os.environ, "PATH": f"{fake}{os.pathsep}{os.environ['PATH']}"})

        assert needed == ["code-review", "architecture-review"]


class TestCountLines:
    """What an untracked file adds: only the lines of a regular file, without following a link or blocking."""

    def test_a_link_to_a_device_counts_nothing(self, tmp_path):
        link = tmp_path / "zero.py"
        link.symlink_to("/dev/zero")

        assert review_paths_module().count_lines(link) == 0

    def test_a_fifo_does_not_block_the_count(self, tmp_path):
        os.mkfifo(tmp_path / "pipe")

        assert review_paths_module().count_lines(tmp_path / "pipe") == 0

    def test_the_last_line_counts_without_its_newline_across_read_chunks(self, tmp_path):
        module = review_paths_module()
        path = tmp_path / "big.txt"
        path.write_text("line\n" * 20000 + "tail")
        assert path.stat().st_size > module.UNTRACKED_CHUNK

        assert module.count_lines(path) == 20001


def test_a_pull_request_counts_every_page_and_both_names_of_a_moved_file(monkeypatch):
    module = review_paths_module()
    rows = [["a.py", None, 1, 2], ["b.py", None, 0, 0], [f"{PKG}/config/x.py", f"{PKG}/output/x.py", 3, 0]]
    listing = "".join(json.dumps(row) + "\n" for row in rows)
    commands = []

    def run(command, **kwargs):
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, listing, "")

    monkeypatch.setattr(module.subprocess, "run", run)

    changes = module.pull_request_changes(7)

    assert "--paginate" in commands[0]
    assert changes == [("a.py", 1, 2), ("b.py", 0, 0), (f"{PKG}/config/x.py", 3, 0), (f"{PKG}/output/x.py", 0, 0)]
    assert "safety-review" in module.reviewers_for(changes)


@pytest.mark.parametrize("code", [0, 1])
def test_a_pull_request_whose_files_cannot_be_read_lists_no_reviewers_and_fails(monkeypatch, code):
    module = review_paths_module()

    def run(command, **kwargs):
        return subprocess.CompletedProcess(command, code, "", "")

    monkeypatch.setattr(module.subprocess, "run", run)

    assert module.pull_request_changes(7) is None
    assert module.main(["--pr", "7"]) == 1


def test_every_module_that_writes_plex_s_database_is_a_safety_path():
    module = review_paths_module()
    writers = [
        file.relative_to(REPO).as_posix() for file in (REPO / PKG).rglob("*.py") if "begin_write(" in file.read_text()
    ]

    assert writers
    assert [name for name in writers if not name.startswith(module.SAFETY_PATHS)] == []


@pytest.mark.parametrize(
    "path",
    [
        "CONTRIBUTING.md",
        "DOCKERHUB_README.md",
        "unraid-templates/media-preview-generator.xml",
        "plugins/emby/README.md",
        "plugins/jellyfin/README.md",
        "nodes/README.md",
        "nodes/macos/README-worker.md",
    ],
)
def test_user_text_outside_docs_gets_a_docs_review(path):
    assert "docs-review" in review_paths_module().reviewers_for([(path, 1, 0)])


@pytest.mark.parametrize("agent", ["code-review", "safety-review", "docs-review", "architecture-review"])
def test_every_reviewer_can_read_a_pull_request_by_number(agent):
    text = (REPO / ".claude" / "agents" / f"{agent}.md").read_text()

    assert "  - Bash(gh pr diff *)\n" in text
    assert "`gh pr diff <n>`" in text
