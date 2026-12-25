"""Flag the mechanical AI-writing tells in text users read.

Usage: python scripts/check_prose.py [paths...]   (no paths: the default set below)

Covers the README and other repo pages, the docs site, the Docker Hub and Unraid text, the app's templates and
JS, and Python string literals (docstrings and comments excluded). Catches only what a regex can: dashes used as
punctuation, a short list of padding words, the British spelling of "analyze" (the app and Plex say "Analyze";
"analyses" is left alone, being also the plural noun) and a word typed twice. The rest of `.claude/rules/writing.md`
needs a reader.

A line containing `prose-ok` is skipped: use it only for strings code must keep matching, such as a reason
stored by an older version.
"""

import ast
import io
import re
import sys
import tokenize
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

DEFAULT_GLOBS = [
    "README.md",
    "CONTRIBUTING.md",
    "SECURITY.md",
    "DOCKERHUB_README.md",
    "AI_POLICY.md",
    "docker-compose.example.yml",
    "nodes/*/docker-compose.yml",
    "ca_profile.xml",
    "unraid-templates/*.xml",
    "unraid-templates/README.md",
    "emby-plugin/README.md",
    "jellyfin-plugin/README.md",
    "nodes/**/README.md",
    "nodes/**/*.py",
    ".github/ISSUE_TEMPLATE/*.yml",
    ".github/PULL_REQUEST_TEMPLATE.md",
    "docs/*.md",
    "docs/*.html",
    "docs/guides/*.md",
    "docs/_includes/*.html",
    "docs/_layouts/*.html",
    "docs/_data/*.yml",
    "docs/llms.txt",
    "media_preview_generator/web/templates/*.html",
    "media_preview_generator/web/static/js/*.js",
    "media_preview_generator/**/*.py",
]
# docs/README.md is the maintainer's guide to the docs folder, not a site page.
SKIP_PATHS = {"docs/README.md"}

# A lone em dash is the app's empty-value placeholder (`value ?? "—"`, `<td>—</td>`, `| — |`), not punctuation.
PLACEHOLDER_DASH = re.compile(r"""(["'`>|]\s*)—+(\s*["'`<|])""")
# ...or the whole of a line or string.
PLACEHOLDER_LINE = re.compile(r"^\s*—+\s*$")
DASH = re.compile(r"[—–]| -- ")
PADDING = re.compile(
    r"\b(genuinely|seamless(?:ly)?|effortless(?:ly)?|quietly|worth noting|worth knowing|it'?s important to note"
    r"|under the hood|out of the box)\b",
    re.IGNORECASE,
)
SPELLING = re.compile(r"\b(?:un)?analys(?:e|ed|er|ers|ing)\b", re.IGNORECASE)
# "on on": one literal space, and nothing around the pair that makes it markup or code ("btn btn--primary",
# blanked Markdown code), which a plain \b(\w+)\s+\1\b reports by the thousand.
DOUBLED = re.compile(r"(?<![\w\-.$/#])([A-Za-z]{2,}) \1(?![\w\-(=:/])", re.IGNORECASE)
FENCE = re.compile(r"^\s*(```|~~~)")
SKIP_MARK = "prose-ok"


def _blank(match: re.Match) -> str:
    """Replace a match with spaces, keeping its newlines so line numbers survive."""
    return re.sub(r"[^\n]", " ", match.group())


def _strip_js_comments(text: str) -> str:
    """Blank out // and /* */ comments. Strings containing // survive well enough (URLs keep their `:`)."""
    text = re.sub(r"/\*.*?\*/", _blank, text, flags=re.DOTALL)
    return re.sub(r"(^|[^:\"'`\\])//[^\n]*", r"\1", text, flags=re.MULTILINE)


def _strip_html(text: str) -> str:
    """Blank out Jinja and HTML comments and <style> blocks, then JS comments inside inline scripts."""
    for pattern in (r"\{#.*?#\}", r"<!--.*?-->", r"<style\b.*?</style>"):
        text = re.sub(pattern, _blank, text, flags=re.DOTALL | re.IGNORECASE)
    return _strip_js_comments(text)


def _markdown_lines(text: str) -> list[str]:
    out, fenced = [], False
    for line in text.splitlines():
        if FENCE.match(line):
            fenced = not fenced
            out.append("")
        else:
            out.append("" if fenced else re.sub(r"`[^`]*`", "", line))
    return out


def _python_lines(text: str) -> list[str]:
    """Keep only the text of string literals that are not docstrings, each on its own source line."""
    tree = ast.parse(text)
    docstrings = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef) and node.body:
            first = node.body[0]
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                docstrings.add((first.value.lineno, first.value.col_offset))
    source = text.splitlines()
    out = [""] * len(source)
    string_tokens = {tokenize.STRING}
    if hasattr(tokenize, "FSTRING_MIDDLE"):
        string_tokens.add(tokenize.FSTRING_MIDDLE)
    for token in tokenize.generate_tokens(io.StringIO(text).readline):
        if token.type not in string_tokens or token.start in docstrings:
            continue
        for offset, part in enumerate(token.string.split("\n")):
            row = token.start[0] - 1 + offset
            if row < len(out):
                out[row] += " " + part
    return out


def _lines(path: Path) -> list[str]:
    text = path.read_text(encoding="utf-8")
    raw = text.splitlines()
    if path.suffix == ".py":
        lines = _python_lines(text)
    elif path.suffix == ".js":
        lines = _strip_js_comments(text).splitlines()
    elif path.suffix == ".html":
        lines = _strip_html(text).splitlines()
    elif path.suffix == ".md":
        lines = _markdown_lines(text)
    else:
        lines = text.splitlines()
    return ["" if SKIP_MARK in original else line for line, original in zip(lines, raw, strict=False)]


def check(path: Path) -> list[str]:
    problems = []
    for number, line in enumerate(_lines(path), start=1):
        bare = "" if PLACEHOLDER_LINE.match(line) else PLACEHOLDER_DASH.sub(r"\1\2", line)
        if path.suffix == ".py":
            # A Python string that is nothing but a dash is a placeholder too.
            bare = re.sub(r"""(['"])—+\1""", "", bare)
        if DASH.search(bare):
            problems.append(f"{number}: dash used as punctuation")
        for match in PADDING.finditer(line):
            problems.append(f"{number}: padding word '{match.group()}'")
        for match in SPELLING.finditer(line):
            problems.append(f"{number}: '{match.group()}' is spelled with a z (analyze)")
        for match in DOUBLED.finditer(line):
            problems.append(f"{number}: doubled word '{match.group()}'")
    return problems


def files(args: list[str]) -> list[Path]:
    if args:
        return [Path(a).resolve() for a in args]
    found: set[Path] = set()
    for pattern in DEFAULT_GLOBS:
        found.update(ROOT.glob(pattern))
    return sorted(p for p in found if p.is_file() and p.relative_to(ROOT).as_posix() not in SKIP_PATHS)


def main(argv: list[str]) -> int:
    failed = 0
    for path in files(argv):
        for problem in check(path):
            print(f"{path.relative_to(ROOT) if path.is_relative_to(ROOT) else path}:{problem}")
            failed += 1
    if failed:
        print(f"\n{failed} problem(s). See .claude/rules/writing.md.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
