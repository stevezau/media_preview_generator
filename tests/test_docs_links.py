"""Every relative link in docs/ lands on a file that exists, inside docs/, at a heading that exists.

Jekyll publishes a link to a missing page or a renamed heading without complaint; the reader finds
out by clicking. Heading ids are kramdown's (GFM parser), which is what the site serves. Links also
have to stay inside docs/: a relative ../CONTRIBUTING.md works on github.com and 404s on the site,
so those use the absolute GitHub URL.
"""

from __future__ import annotations

import ast
import re
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit

import pytest

from scripts.generate_llms_full import published_sources

pytestmark = [pytest.mark.tooling, pytest.mark.docs]

REPO = Path(__file__).resolve().parent.parent
DOCS = REPO / "docs"
SITE_HOST = "mediapreviewgenerator.dev"
APP_SITE_LINK = re.compile(rf"https://{re.escape(SITE_HOST)}(?:/[A-Za-z0-9_./#-]*)?")
# docs.yml adds the plugin manifest at deploy time; a local build never has it.
DEPLOY_TIME_PATHS = {"/jellyfin-plugin/manifest.json"}

LINK = re.compile(r"\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
# A reference-style definition, `[label]: target` (comparison.md cites its sources this way).
LINK_DEFINITION = re.compile(r"^ {0,3}\[(?!\^)[^\]]+\]:\s*(\S+)", re.MULTILINE)
HEADING = re.compile(r"^#{1,6}\s+(.+?)\s*$", re.MULTILINE)
FENCE = re.compile(r"^```.*?^```", re.MULTILINE | re.DOTALL)
HTML_ID = re.compile(r"""\sid=["']([A-Za-z0-9_-]+)["']""")
HTML_TAG = re.compile(r"<[^>]+>")
SERVED_HEADING_ID = re.compile(r'<h[1-6][^>]*\sid="([^"]+)"')
SKIP_PREFIXES = ("http://", "https://", "mailto:", "tel:", "{{", "{%")
# A table's second line, `|---|:--:|`, and the pipes that split a row into cells (`\|` is a pipe in the text).
TABLE_DELIMITER = re.compile(r"^\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)*\|?$")
CELL_PIPE = re.compile(r"(?<!\\)\|")

SERVERS = REPO / "media_preview_generator" / "servers"
READINESS_GUIDE = DOCS / "guides" / "previews-readiness.md"
# Row labels the Setup Health guide doesn't quote in full, with the words it uses for them instead.
GUIDE_WORDING = {
    "Chapter thumbnails cannot be registered": "cannot be registered",
    "Loudness measurements cannot be stored": "cannot be stored",
    "Plex's own loudness analysis is off in this app's libraries": "off in this app's libraries",
    "Plex's own voice activity detection is off in this app's libraries": "off in this app's libraries",
    "No libraries are chosen": "Libraries are chosen",
    "Jellyfin's daily 'Generate Trickplay Images' task": "Jellyfin's or Emby's daily 'Generate Trickplay Images' task",
    "Emby scan-time extraction": "scan-time extraction rows",
    # Rows about the connection and the version, which the two sections of those names cover.
    "Plex reachable": "## Connection",
    "Couldn't read this server's settings": "## Connection",
    "Emby version": "## Server version",
    "Jellyfin version": "## Server version",
}


def _slugify(text: str) -> str:
    """The id kramdown's GFM parser gives a heading: what GitHub Pages and our Jekyll build serve.

    Checked against Shortlist's deployed pages (its tests/unit/test_docs_links.py): underscores are
    kept, leading non-letters are dropped, and runs are not collapsed ("A / B" -> "a--b"). The spaces
    before a trailing tag stay too: "Connection  <a id=...></a>" is served as #connection--.
    """
    text = HTML_TAG.sub("", text)
    text = re.sub(r"`([^`]*)`", r"\1", text)
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"^[^a-zA-Z]+", "", text)
    text = re.sub(r"[^a-zA-Z0-9 _-]", "", text)
    return text.replace(" ", "-").lower()


def _anchors(path: Path) -> set[str]:
    text = FENCE.sub("", path.read_text(encoding="utf-8", errors="replace"))  # "# comment" in code isn't a heading
    found = set(HTML_ID.findall(text))
    seen: dict[str, int] = {}
    for raw in HEADING.findall(text):
        slug = _slugify(raw)
        count = seen.get(slug, 0)
        found.add(slug if count == 0 else f"{slug}-{count}")  # kramdown numbers repeats: x, x-1, x-2
        seen[slug] = count + 1
    return found


def _pages() -> list[Path]:
    # The published pages plus the docs hub, which is only read on github.com.
    return sorted([*published_sources(DOCS), DOCS / "README.md"])


@pytest.mark.parametrize("page", _pages(), ids=lambda p: p.relative_to(DOCS).as_posix())
def test_every_relative_link_resolves(page: Path) -> None:
    broken: list[str] = []
    text = FENCE.sub("", page.read_text(encoding="utf-8", errors="replace"))
    for target in LINK.findall(text) + LINK_DEFINITION.findall(text):
        if target.startswith(SKIP_PREFIXES):
            continue
        url, _, fragment = target.partition("#")
        if not url:
            if fragment and fragment not in _anchors(page):
                broken.append(f"#{fragment}: this page has no such heading")
            continue
        if url.startswith("/"):
            continue  # a site path; Jekyll's permalinks decide it
        resolved = (page.parent / url.split("?", 1)[0]).resolve()
        if DOCS.resolve() not in resolved.parents:
            broken.append(f"{url}: leaves docs/, so it 404s on the site (use the absolute GitHub URL)")
        elif not resolved.exists():
            broken.append(f"{url}: no such file")
        elif fragment and resolved.suffix == ".md" and fragment not in _anchors(resolved):
            broken.append(f"{url}#{fragment}: {resolved.name} has no such heading")
    assert not broken, f"{page.relative_to(DOCS)} links nowhere:\n  " + "\n  ".join(broken)


def test_heading_ids_match_what_the_site_serves(site: Path) -> None:
    # The link check is only as good as _slugify: an id it predicts that kramdown never emits lets a
    # dead #anchor through. Compare both ways against the ids the real build gave every heading.
    wrong: list[str] = []
    for page in published_sources(DOCS):
        relative = page.relative_to(DOCS).with_suffix("").as_posix()
        html = (site / ("" if relative == "index" else relative) / "index.html").read_text(encoding="utf-8")
        predicted = _anchors(page)
        served = set(SERVED_HEADING_ID.findall(html))
        wrong += [f"{relative}: served #{i}, not predicted" for i in sorted(served - predicted)]
        wrong += [f"{relative}: predicted #{i}, not on the page" for i in sorted(predicted) if f'id="{i}"' not in html]
    assert wrong == []


class _LinksAndIds(HTMLParser):
    def __init__(self, text: str) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[str] = []
        self.ids: set[str] = set()
        self.feed(text)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr = dict(attrs)
        if tag == "a" and attr.get("href"):
            self.links.append(attr["href"])
        if attr.get("id"):
            self.ids.add(attr["id"])


@pytest.mark.parametrize("page", _pages(), ids=lambda p: p.relative_to(DOCS).as_posix())
def test_no_heading_carries_a_kramdown_id_attribute(page: Path) -> None:
    # github.com prints "{#id}" as part of the heading and builds its anchor from it; use <a id="..."></a>.
    headings = HEADING.findall(FENCE.sub("", page.read_text(encoding="utf-8")))
    assert [heading for heading in headings if "{#" in heading] == []


def _uneven_table_rows(text: str) -> list[str]:
    """The table rows that don't have as many cells as their table's header."""

    def cells(line: str) -> int:
        return len(CELL_PIPE.split(line.strip().removeprefix("|").removesuffix("|")))

    lines = [re.sub(r"^\s*(?:>\s?)*", "", line) for line in FENCE.sub("", text).splitlines()]
    uneven = []
    columns = 0  # of the table the current line is in; 0 outside one
    for number, line in enumerate(lines):
        if "|" not in line:
            columns = 0
        elif columns:
            if cells(line) != columns:
                uneven.append(line)
        elif number and "-" in line and TABLE_DELIMITER.match(line.strip()) and "|" in lines[number - 1]:
            columns = cells(lines[number - 1])
            if cells(line) != columns:
                uneven.append(line)
    return uneven


def test_uneven_table_rows_are_found() -> None:
    table = "| a | b |\n|---|---|\n| 1 | x \\| y |\n| 1 | 2 | 3 |\n> | c |\n\n```\n| a | b |\n|---|---|\n| 1 |\n```\n"
    assert _uneven_table_rows(table) == ["| 1 | 2 | 3 |", "| c |"]


@pytest.mark.parametrize(
    "page",
    [*_pages(), REPO / "README.md", REPO / "DOCKERHUB_README.md", *sorted((REPO / "nodes").rglob("*.md"))]
    + [*sorted(REPO.glob("*-plugin/**/README.md"))],
    ids=lambda p: p.relative_to(REPO).as_posix(),
)
def test_every_table_row_has_as_many_cells_as_its_header(page: Path) -> None:
    # github.com drops the extra cell; the docs site grows a column with no heading.
    assert _uneven_table_rows(page.read_text(encoding="utf-8")) == []


def _literal_strings(node: ast.expr) -> list[str]:
    """The strings an expression is written as: a literal, or either side of ``a if x else b``."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, ast.IfExp):
        return _literal_strings(node.body) + _literal_strings(node.orelse)
    return []


def _readiness_row_labels() -> set[str]:
    """Every Setup Health row label written out in servers/*.py, in each of its states.

    A label is a ``"label"`` entry, a ``label...`` keyword or variable, the second argument of ``RecommendedSetting``
    or the third of ``app_check``. Labels put together at run time (a library's name, a version) aren't covered.
    """
    positions = {"RecommendedSetting": 1, "app_check": 2}
    found: set[str] = set()
    for path in SERVERS.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            values: list[ast.expr] = []
            if isinstance(node, ast.Dict):
                values = [
                    value
                    for key, value in zip(node.keys, node.values, strict=True)
                    if isinstance(key, ast.Constant) and key.value == "label"
                ]
            elif isinstance(node, ast.keyword) and (node.arg or "").startswith("label"):
                values = [node.value]
            elif isinstance(node, ast.Assign):
                if any(isinstance(t, ast.Name) and t.id.endswith("label") for t in node.targets):
                    values = [node.value]
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in positions:
                at = positions[node.func.id]
                values = node.args[at : at + 1]
            found.update(text for value in values for text in _literal_strings(value))
    # The two Plex native-job buttons are labels too, but of a button, not of a row.
    return found - {"Set to Never", "Turn off in this app's libraries"}


def test_the_setup_health_guide_names_every_row_the_app_shows() -> None:
    # A reader looks up the row they see; a renamed row must be renamed in the guide too.
    guide = re.sub(r'\s*<a id="[^"]*"></a>', "", READINESS_GUIDE.read_text(encoding="utf-8")).replace("**", "")
    labels = _readiness_row_labels()
    assert {"Scan my library automatically", "Trickplay enabled in Jellyfin", "Plex also analyses loudness"} <= labels
    assert sorted(label for label in labels if GUIDE_WORDING.get(label, label) not in guide) == []
    assert sorted(set(GUIDE_WORDING) - labels) == []


def _links_outside_the_site() -> list[tuple[str, str]]:
    """(file, URL) for every link to the site in what ships with the app, the nodes and the READMEs."""
    sources = [REPO / "README.md", REPO / "DOCKERHUB_README.md", *(REPO / "nodes").rglob("*.md")]
    sources += [
        p
        for folder in ("media_preview_generator", "nodes")
        for p in (REPO / folder).rglob("*")
        if p.suffix in {".py", ".html", ".js"}
    ]
    return [
        (path.relative_to(REPO).as_posix(), url.rstrip("."))
        for path in sorted(sources)
        for url in APP_SITE_LINK.findall(path.read_text(encoding="utf-8", errors="replace"))
    ]


def test_every_link_to_a_site_page_or_heading_lands(site: Path) -> None:
    # The Markdown test above never sees layouts, _data, the app's help links or the READMEs.
    pages: dict[str, _LinksAndIds] = {}
    links = _links_outside_the_site()
    assert links, "no link to the site found in the app or the READMEs"
    for path in site.rglob("*.html"):
        text = path.read_text(encoding="utf-8")
        if 'http-equiv="refresh"' in text:  # a redirect stub from jekyll-redirect-from
            continue
        relative = path.relative_to(site).as_posix()
        parsed = _LinksAndIds(text)
        pages["/" + relative.removesuffix("index.html")] = parsed
        url = f"https://{SITE_HOST}/{relative.removesuffix('index.html')}"
        links += [(relative, urljoin(url, href)) for href in parsed.links]

    broken = set()
    for source, link in links:
        parts = urlsplit(link)
        if parts.scheme not in ("http", "https") or parts.netloc != SITE_HOST:
            continue
        target = unquote(parts.path) or "/"
        if target in DEPLOY_TIME_PATHS:
            continue
        file = site / target.lstrip("/")
        if not (file.is_file() or (file / "index.html").is_file()):
            broken.add(f"{source}: {link} (no such page)")
        elif parts.fragment and target in pages and unquote(parts.fragment) not in pages[target].ids:
            broken.add(f"{source}: {link} (no such heading)")
    assert not broken, "\n".join(sorted(broken))
