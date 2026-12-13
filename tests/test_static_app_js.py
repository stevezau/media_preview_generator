"""
Structural guards on the templates and queue wording the dashboard ships.
"""


class TestNoLiteralScriptTagsInsideTemplateInlineScripts:
    """A literal `<script>` or `</script>` token inside an inline JS string
    or comment terminates the surrounding <script> tag at the embedded
    `</script>` (the HTML parser doesn't know about JS comments) and the
    rest of the script gets parsed as HTML. Browsers report this as
    'Unexpected end of input'.

    Real bug from CI: setup.html had `// "Movies <script>alert(1)</script>"`
    inside a JS comment explaining XSS escaping. The HTML parser closed
    the wizard's <script> at that embedded </script>, the wizard's
    handlers never attached, and the e2e folder_picker test (and every
    wizard test downstream) timed out waiting for #manualPlexUrl to
    become visible after a vendor button click.

    Only checks templates with INLINE <script> blocks (excludes
    src=-only loaders).
    """

    def test_no_literal_script_close_inside_template_inline_scripts(self):
        import re
        from pathlib import Path

        TEMPLATES = Path(__file__).resolve().parent.parent / "media_preview_generator" / "web" / "templates"
        offending = []
        # Capture text between <script ...> and </script> when the tag has
        # no src= attribute (i.e. inline script body).
        inline_re = re.compile(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", re.DOTALL | re.IGNORECASE)
        for tpl in sorted(TEMPLATES.rglob("*.html")):
            text = tpl.read_text(encoding="utf-8")
            for m in inline_re.finditer(text):
                body = m.group(1)
                # Look for either `<script` or `</script` literally inside
                # the inline body (case-insensitive — same as how the
                # HTML parser tokenizes).
                if re.search(r"<\s*/?\s*script", body, re.IGNORECASE):
                    # Pull a snippet for the failure message.
                    bad = re.search(r".{0,40}<\s*/?\s*script.{0,40}", body, re.IGNORECASE)
                    offending.append(
                        f"{tpl.relative_to(TEMPLATES.parent)} contains literal <script> token in inline JS: {bad.group(0).strip()!r}"
                    )

        assert not offending, (
            "Inline <script> blocks must not contain a literal `<script>` or `</script>` token, "
            "even inside a JS string or comment — the HTML parser doesn't know about JS comments "
            "and will terminate the script tag at the embedded </script>, breaking every handler "
            "downstream. Split the literal: 'foo</scr' + 'ipt>bar', or describe it without the "
            "literal token. Offenders:\n  " + "\n  ".join(offending)
        )


def test_backend_queued_messages_use_colon_form() -> None:
    from media_preview_generator.web.job_gate import format_wait_message

    assert format_wait_message(3).startswith("Queued: waiting to start")
