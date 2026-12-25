"""Every class a stylesheet styles is one something renders."""

from __future__ import annotations

import re
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent.parent / "media_preview_generator"
CSS = PACKAGE / "web" / "static" / "css"

# Class names a script joins from a fixed start and a value ('lh-bar-' + feature). The start must still be in the code.
BUILT_FROM_PARTS = (
    "insp-bar-",
    "insp-dot-",
    "insp-t-",
    "is-",
    "lh-bar-",
    "lh-logo-",
    "lh-sw-",
    "ov-nt-",
    "ov-vtag-",
)
# Put on elements by Bootstrap's own scripts and variants, so no source of ours spells them.
FROM_BOOTSTRAP = {"btn-success", "spinner-grow", "tooltip-inner"}


def _styled_classes() -> dict[str, set[str]]:
    classes: dict[str, set[str]] = {}
    for path in CSS.rglob("*.css"):
        text = re.sub(r"/\*.*?\*/", "", path.read_text(), flags=re.S)
        for selector in re.findall(r"([^{}]+)\{", text):
            if selector.strip().startswith("@"):
                continue
            # A quoted attribute value (href$=".mkv") is not a class.
            selector = re.sub(r"\"[^\"]*\"|'[^']*'", "", selector)
            for name in re.findall(r"\.(-?[A-Za-z_][\w-]*)", selector):
                classes.setdefault(name, set()).add(path.name)
    return classes


def test_every_styled_class_is_rendered_by_a_template_script_or_module() -> None:
    sources = [*PACKAGE.rglob("*.py"), *PACKAGE.rglob("*.html"), *(PACKAGE / "web" / "static" / "js").glob("*.js")]
    code = "".join(path.read_text() for path in sources)
    words = set(re.findall(r"[A-Za-z_][\w-]*", code))

    def rendered(name: str) -> bool:
        if name in words or name in FROM_BOOTSTRAP:
            return True
        return any(name.startswith(start) and start in code for start in BUILT_FROM_PARTS)

    unused = {name: sorted(files) for name, files in _styled_classes().items() if not rendered(name)}
    assert not unused, unused
