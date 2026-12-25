"""A guard on the templates' inline scripts: no stray ``</script>`` inside one."""

from html.parser import HTMLParser
from pathlib import Path

import pytest

TEMPLATES = Path(__file__).resolve().parent.parent / "media_preview_generator" / "web" / "templates"


class _StrayScriptEnds(HTMLParser):
    """The lines of every ``</script>`` that closes nothing.

    Like a browser, the parser ends a script at the first ``</script>``, even one inside a JS string or comment, so the
    script's own closing tag is then left over.
    """

    def __init__(self) -> None:
        super().__init__()
        self.lines: list[int] = []
        self._in_script = False

    def handle_starttag(self, tag, attrs):
        if tag == "script":
            self._in_script = True

    def handle_endtag(self, tag):
        if tag != "script":
            return
        if not self._in_script:
            self.lines.append(self.getpos()[0])
        self._in_script = False


def _stray_script_ends(html: str) -> list[int]:
    parser = _StrayScriptEnds()
    parser.feed(html)
    parser.close()
    return parser.lines


@pytest.mark.parametrize(
    "script",
    [
        "<script>const a = '</script>';\nfoo()</script>",
        "<script>// <script>x</script>\nfoo()</script>",
    ],
    ids=["closing-tag-in-a-string", "script-pair-in-a-comment"],
)
def test_the_check_sees_a_script_cut_short(script):
    assert _stray_script_ends(script) == [2]


def test_no_template_has_a_script_tag_that_ends_an_inline_script_early():
    """Real bug from CI: setup.html had ``// "Movies <script>alert(1)</script>"`` in a JS comment.

    The wizard's script ended there, its handlers never attached, and every wizard browser test timed out. Split the
    literal ('</scr' + 'ipt>') or describe it without the token.
    """
    offending = {
        str(tpl.relative_to(TEMPLATES)): lines
        for tpl in sorted(TEMPLATES.rglob("*.html"))
        if (lines := _stray_script_ends(tpl.read_text(encoding="utf-8")))
    }

    assert offending == {}
