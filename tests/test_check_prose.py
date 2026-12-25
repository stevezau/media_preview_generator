"""scripts/check_prose.py: what it flags and what it leaves alone."""

import importlib.util
from pathlib import Path

import pytest

pytestmark = pytest.mark.tooling

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_prose.py"
spec = importlib.util.spec_from_file_location("check_prose", SCRIPT)
assert spec is not None and spec.loader is not None
check_prose = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check_prose)


def _check(tmp_path: Path, name: str, text: str) -> list[str]:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return check_prose.check(path)


@pytest.mark.parametrize("dash", ["—", "–", " -- "])
def test_a_dash_joining_words_is_flagged(tmp_path: Path, dash: str) -> None:
    assert _check(tmp_path, "page.md", f"Previews build nightly{dash}or weekly.\n") == ["1: dash used as punctuation"]


def test_padding_words_are_flagged(tmp_path: Path) -> None:
    assert _check(tmp_path, "page.md", "It works out of the box.\n") == ["1: padding word 'out of the box'"]


@pytest.mark.parametrize(
    ("text", "flagged"),
    [
        ("Plex analyzes files. Both analyses ran.", 1),
        ("Analyzing now, then it is analyzed.", 2),
        ("The `analyzed` key.", 0),
        ("The value not_analyzed stays.", 0),
    ],
)
def test_american_spelling_of_analyze_is_flagged(tmp_path: Path, text: str, flagged: int) -> None:
    assert len(_check(tmp_path, "page.md", text)) == flagged


def test_plex_own_analyze_label_is_left_alone(tmp_path: Path) -> None:
    assert _check(tmp_path, "page.md", "Click Analyze in Plex.\n") == []


@pytest.mark.parametrize(
    ("text", "found"),
    [("Turn it on on the node.", "on on"), ("Open the the page.", "the the"), ("It is turned On on.", "On on")],
)
def test_a_doubled_word_is_flagged(tmp_path: Path, text: str, found: str) -> None:
    assert _check(tmp_path, "page.md", text + "\n") == [f"1: doubled word '{found}'"]


@pytest.mark.parametrize(
    "text",
    [
        '<a class="btn btn--primary">Save</a>',
        "Run `a` b b-roll.",
        "Set media media_path, or path path/to.",
        "Call print print(x).",
        "Two  spaces  spaces.",
    ],
)
def test_markup_and_code_are_no_doubled_word(tmp_path: Path, text: str) -> None:
    assert _check(tmp_path, "page.md", text + "\n") == []


def test_markdown_code_is_ignored(tmp_path: Path) -> None:
    text = "Run `a — b` here.\n\n```\nx — y\n```\n"
    assert _check(tmp_path, "page.md", text) == []


def test_js_comments_are_ignored_but_strings_are_not(tmp_path: Path) -> None:
    text = '// a — comment\n/* block — comment */\nconst label = "Saved — done";\nconst u = "https://x.dev";\n'
    assert _check(tmp_path, "x.js", text) == ["3: dash used as punctuation"]


def test_a_lone_dash_placeholder_is_allowed(tmp_path: Path) -> None:
    text = 'const v = value ?? "—";\nconst cell = `<td>—</td>`;\nconst s = "——";\n    —\n'
    assert _check(tmp_path, "x.js", text) == []


def test_a_markdown_table_placeholder_is_allowed(tmp_path: Path) -> None:
    assert _check(tmp_path, "page.md", "| Setting | Default |\n| --- | — |\n") == []


def test_python_docstrings_and_comments_are_ignored(tmp_path: Path) -> None:
    text = '"""Module — doc."""\n\n\ndef f() -> str:\n    """Func — doc."""\n    # a — comment\n    return "ok"\n'
    assert _check(tmp_path, "m.py", text) == []


def test_python_string_literal_is_flagged_on_its_own_line(tmp_path: Path) -> None:
    text = 'MSG = (\n    "first part, "\n    "second — part"\n)\nname = "x"\nf"{name} — done"\n'
    assert _check(tmp_path, "m.py", text) == ["3: dash used as punctuation", "6: dash used as punctuation"]


def test_python_lone_dash_string_is_allowed(tmp_path: Path) -> None:
    assert _check(tmp_path, "m.py", 'EMPTY = "—"\n') == []


@pytest.mark.parametrize("escape", [r"\u2013", r"\u2014"])
@pytest.mark.parametrize("name", ["m.js", "m.py"])
def test_a_dash_written_as_an_escape_is_punctuation_too(tmp_path: Path, name: str, escape: str) -> None:
    assert _check(tmp_path, name, f'label = "Showing 1{escape}50";\n') == ["1: dash used as punctuation"]


@pytest.mark.parametrize(
    ("name", "text"),
    [("m.js", r"""cell = value ?? "\u2014";"""), ("m.py", r'''EMPTY = "\u2014"''')],
)
def test_an_escaped_lone_em_dash_is_the_empty_value_placeholder(tmp_path: Path, name: str, text: str) -> None:
    assert _check(tmp_path, name, text + "\n") == []


def test_prose_ok_marker_skips_the_line(tmp_path: Path) -> None:
    text = 'OLD_REASON = "kept — old wording"  # prose-ok: stored by older versions\n'
    assert _check(tmp_path, "m.py", text) == []


def test_jinja_html_comments_and_style_are_ignored(tmp_path: Path) -> None:
    text = "{# a — note #}\n<!-- b — note -->\n<style>\n.a::after { content: '— x'; }\n</style>\n<p>Saved — done</p>\n"
    assert _check(tmp_path, "page.html", text) == ["6: dash used as punctuation"]


@pytest.mark.docs
def test_default_set_covers_user_text() -> None:
    found = {p.relative_to(check_prose.ROOT).as_posix() for p in check_prose.files([])}
    assert {"README.md", "docs/guides.md", "media_preview_generator/web/static/js/app.js"} <= found
    assert {"AI_POLICY.md", "docker-compose.example.yml", "nodes/worker/docker-compose.yml"} <= found
    assert "nodes/plex-db/docker-compose.yml" in found
    assert "media_preview_generator/web/templates/setup.html" in found
    assert "docs/README.md" in found


def test_main_exits_nonzero_on_problems(tmp_path: Path) -> None:
    bad = tmp_path / "bad.md"
    bad.write_text("one — two\n", encoding="utf-8")
    good = tmp_path / "good.md"
    good.write_text("one, two\n", encoding="utf-8")
    assert check_prose.main([str(bad)]) == 1
    assert check_prose.main([str(good)]) == 0
