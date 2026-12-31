"""README.md, DOCKERHUB_README.md, pyproject.toml's one-line description and docs/llms.txt: the shape they must keep,
and the links of every other Markdown file outside docs/ (``test_docs_links.py`` has those).

Each fails on a regression someone would actually ship: a relative link on Docker Hub (which has no
repo to resolve it against), a README section that drifted back, a badge in the wrong colour, or an
llms.txt that stopped listing a docs page.
"""

from __future__ import annotations

import re
import subprocess
import tomllib
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
import yaml

pytestmark = [pytest.mark.tooling, pytest.mark.docs]

REPO_ROOT = Path(__file__).resolve().parent.parent
README = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
DOCKERHUB = (REPO_ROOT / "DOCKERHUB_README.md").read_text(encoding="utf-8")
LLMS = (REPO_ROOT / "docs" / "llms.txt").read_text(encoding="utf-8")
CONFIG = yaml.safe_load((REPO_ROOT / "docs" / "_config.yml").read_text(encoding="utf-8"))
ROOT = f"{CONFIG['url']}{CONFIG.get('baseurl') or ''}/"
LINK_TARGET = re.compile(r"\]\(([^)\s]+)\)|(?:src|href)=\"([^\"]+)\"")
README_SECTIONS = ["What it takes over", "You decide how it's done", "Quick start", "What it looks like", "Features",
                   "Where it fits", "Documentation", "Support the project", "Get help", "License"]  # fmt: skip


def _targets(text: str) -> list[str]:
    return [a or b for a, b in LINK_TARGET.findall(text)]


def _shields() -> dict[str, str]:
    return dict(re.findall(r"^\[([\w-]+)-shield\]: (\S+)$", README, re.MULTILINE))


def _shared_section(text: str, heading: str) -> str:
    """One section, minus what differs by design: link targets, <sub> versus _italic_ captions, line
    wrapping, and the README's badge definitions after its last section."""
    section = text.split(f"\n## {heading}\n", 1)[1].split("\n## ", 1)[0].split("\n<!--", 1)[0]
    section = re.sub(r"\]\([^)\s]+\)", "]()", section)
    section = re.sub(r"</?sub>|^_|_$", "", section, flags=re.MULTILINE)
    return " ".join(section.split())


def test_every_relative_link_outside_docs_lands_on_a_file() -> None:
    listed = subprocess.run(
        ["git", "ls-files", "-z", "*.md"], cwd=REPO_ROOT, check=True, capture_output=True, text=True
    )
    files = [REPO_ROOT / name for name in listed.stdout.split("\0") if name and not name.startswith("docs/")]
    assert REPO_ROOT / "plugins" / "jellyfin" / "README.md" in files

    broken = [
        f"{path.relative_to(REPO_ROOT)}: {target}"
        for path in files
        for target in _targets(re.sub(r"```.*?```", "", path.read_text(encoding="utf-8"), flags=re.DOTALL))
        if not re.match(r"[a-z][a-z0-9+.-]*:|#|\{|<", target) and not (path.parent / target.split("#")[0]).exists()
    ]

    assert broken == []


class TestReadme:
    def test_sections_in_order(self) -> None:
        headings = re.findall(r"^## (.+)$", README, re.MULTILINE)
        assert headings == README_SECTIONS

    def test_release_badge_shows_githubs_latest_release(self) -> None:
        # Plugin releases are never marked "latest" (#297), so GitHub's latest is the app's. A `filter=`
        # makes shields.io pick the newest matching tag by date instead, and that was an emby-plugin tag.
        assert "filter" not in parse_qs(urlsplit(_shields()["release"]).query)

    def test_hero_is_the_video_with_a_link_to_its_credits(self) -> None:
        # github.com swaps a link to a video uploaded to GitHub for a player when it is alone in its paragraph. The
        # GitHub app doesn't, and shows what the link holds: a picture here, where a bare address was a line of text.
        assert re.search(
            r"\n\n\[!\[[^\]]+\]\(docs/images/video-play\.webp\)\]\(https://github\.com/user-attachments/assets/[0-9a-f-]+\)"
            r"\n\n<sub>\[Watch on YouTube\]\(https://www\.youtube\.com/watch\?v=rbiE7f-SCQs\) &middot; "
            r"\[[^\]]+\]\(docs/credits\.md#the-video\)</sub>\n",
            README,
        )

    def test_the_landing_page_lists_the_same_jobs(self) -> None:
        table = README.split("## What it takes over\n\n", 1)[1].split("\n\n", 1)[0].splitlines()[2:]
        rows = [[cell.strip() for cell in line.strip("|").split("|")] for line in table]
        readme_jobs = []
        for name, runs_on, plex, emby, jellyfin in rows:
            title, page, anchor = re.match(r"\[([^\]]+)\]\(docs/([\w-]+)\.md(#[\w-]+)?\)", name).groups()
            assert plex == "Yes" and emby == jellyfin and emby in ("Yes", "No"), title
            readme_jobs.append((title, f"/{page}/{anchor or ''}", runs_on, emby == "No"))
        jobs = yaml.safe_load((REPO_ROOT / "docs" / "_data" / "jobs.yml").read_text(encoding="utf-8"))
        assert [(j["name"], j["url"], j["runs_on"], j.get("plex_only", False)) for j in jobs] == readme_jobs


class TestDockerHubReadme:
    def test_hero_picture_opens_the_video_and_is_credited_under_its_licence(self) -> None:
        # Docker Hub has no player. CC BY 3.0 requires the credit wherever Caminandes frames are shown.
        assert "/docs/images/video-play.webp)](https://www.youtube.com/watch?v=rbiE7f-SCQs)" in DOCKERHUB
        assert re.search(
            r"_Caminandes: Gran Dillama, \(CC\) Blender Foundation \| caminandes\.com,[^_]*CC BY 3\.0[^_]*_", DOCKERHUB
        )

    def test_every_link_and_image_is_absolute(self) -> None:
        relative = [t for t in _targets(DOCKERHUB) if not t.startswith(("http://", "https://", "#", "mailto:"))]
        assert relative == []

    def test_fits_docker_hubs_limit_and_skips_github_only_syntax(self) -> None:
        assert len(DOCKERHUB) <= 25_000
        assert not re.search(r"\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]", DOCKERHUB)

    def test_carries_the_readme_story(self) -> None:
        headings = re.findall(r"^## (.+)$", DOCKERHUB, re.MULTILINE)
        assert [h for h in headings if h in README_SECTIONS] == README_SECTIONS

    @pytest.mark.parametrize("heading", README_SECTIONS)
    def test_section_matches_the_readme(self, heading: str) -> None:
        # Both files carry the same copy by hand; an edit that reached only one of them fails here.
        assert _shared_section(DOCKERHUB, heading) == _shared_section(README, heading)

    def test_the_one_line_description_fits(self) -> None:
        # The release workflow copies this line to Docker Hub, which rejects more than 100 characters.
        description = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"][
            "description"
        ]
        assert len(description) <= 100, f"{len(description)} characters"


class TestLlmsTxt:
    def test_opens_with_the_question_it_answers(self) -> None:
        body = LLMS.split("---\n", 2)[2]
        assert body.startswith("# Media Preview Generator\n\n> ")
        assert "?" in body.split("\n\n", 2)[1]

    def test_full_file_is_the_first_link(self) -> None:
        body = LLMS.split("---\n", 2)[2]
        first = re.search(r"https?://\S+", body).group(0)
        assert first.rstrip(".,)") == f"{ROOT}llms-full.txt"

    def test_every_docs_page_is_linked_with_a_description(self) -> None:
        docs = LLMS.split("\n## Docs", 1)[1]
        urls = [ROOT] + [ROOT + url.strip("/") + "/" for url in _nav_urls()]
        for url in urls:
            assert re.search(rf"^- \[[^\]]+\]\({re.escape(url)}\): \S", docs, re.MULTILINE), url

    def test_has_a_status_line_and_a_bold_distinction(self) -> None:
        assert re.search(r"^Status: ", LLMS, re.MULTILINE)
        how = LLMS.split("## How it differs", 1)[1].split("\n## ", 1)[0]
        # The distinction is the paragraph that opens in bold; the bullets above it start with "- ".
        assert re.search(r"^\*\*[^*]+\*\*", how, re.MULTILINE), "no bold distinction paragraph"


def _nav_urls() -> list[str]:
    urls = []
    for entry in CONFIG["nav"]:
        urls.append(entry["url"])
        urls.extend(child["url"] for child in entry.get("children", []))
    return urls
