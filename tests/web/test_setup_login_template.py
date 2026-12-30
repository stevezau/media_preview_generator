"""Markup contract for the redesigned setup wizard and login pages (IDs the scripts and e2e tests select)."""

from __future__ import annotations

import re

import pytest
from flask import render_template

from media_preview_generator.web import auth
from tests.helpers.sign_in import sign_in

SHARED_FLASK_APP = True

FORGOT_TOKEN_DOCS = "https://mediapreviewgenerator.dev/getting-started/#authentication-token"


def _login_html(flask_app, **context) -> str:
    with flask_app.test_request_context("/login"):
        return render_template("login.html", **context)


@pytest.fixture
def setup_html(client) -> str:
    auth.choose_first_token("a-token-i-chose")  # a new install asks for one before /setup opens
    sign_in(client)
    return client.get("/setup").get_data(as_text=True)


class TestLoginPage:
    def test_token_field_keeps_ids_and_has_one_submit_when_page_renders(self, flask_app):
        html = _login_html(flask_app)

        assert re.search(r'<input[^>]*id="token"[^>]*name="token"[^>]*required[^>]*autofocus', html)
        assert 'type="password"' in html
        assert 'name="csrf_token"' in html
        assert html.count('type="submit"') == 1

    def test_reveal_toggle_is_a_labelled_non_submit_button_when_page_renders(self, flask_app):
        html = _login_html(flask_app)

        button = re.search(r'<button[^>]*id="tokenReveal"[^>]*>', html).group(0)
        assert 'type="button"' in button
        assert 'aria-label="Show access token"' in button
        assert 'aria-pressed="false"' in button

    @pytest.mark.parametrize("context", [{}, {"page_expired": True}])
    def test_no_forgotten_token_help_until_a_sign_in_fails(self, flask_app, context):
        html = _login_html(flask_app, **context)

        assert FORGOT_TOKEN_DOCS not in html
        assert "aria-describedby" not in html

    @pytest.mark.parametrize("context", [{"error": "Invalid token"}, {"rate_limited": True}])
    def test_links_to_forgotten_token_docs_when_sign_in_failed_or_was_rate_limited(self, flask_app, context):
        html = _login_html(flask_app, **context)

        alert = html[html.index('id="loginAlert"') : html.index("<form")]
        assert f'href="{FORGOT_TOKEN_DOCS}"' in alert
        assert re.search(r'<input[^>]*id="token"[^>]*aria-describedby="loginAlert"', html)

    @pytest.mark.parametrize(
        "context", [{}, {"error": "Invalid token"}, {"rate_limited": True}, {"page_expired": True}]
    )
    def test_never_shows_where_the_token_is_kept(self, flask_app, context):
        html = _login_html(flask_app, **context)

        for place in ("auth.json", "WEB_AUTH_TOKEN", "docker"):
            assert place not in html

    def test_wrong_token_shows_danger_alert_and_marks_field_invalid(self, flask_app):
        html = _login_html(flask_app, error="Invalid token")

        assert "alert-danger" in html
        assert "didn&rsquo;t work" in html
        assert 'aria-invalid="true"' in html

    def test_rate_limited_shows_warning_without_invalid_field(self, flask_app):
        html = _login_html(flask_app, rate_limited=True)

        assert "Too many attempts" in html
        assert "alert-danger" not in html
        assert "aria-invalid" not in html

    def test_expired_page_shows_warning_when_flagged(self, flask_app):
        html = _login_html(flask_app, page_expired=True)

        assert "This sign-in page expired" in html
        assert "alert-danger" not in html

    def test_head_has_the_icons_and_applies_the_saved_theme_before_any_stylesheet(self, flask_app):
        head = _login_html(flask_app).split("</head>")[0]

        for icon in ("favicon.svg", "favicon-32.png", "icon.png"):
            assert f'href="/static/images/{icon}"' in head
        assert head.index("localStorage.getItem('theme')") < head.index('rel="stylesheet"')


class TestSetupPage:
    def test_step_labels_name_what_each_step_does_when_page_renders(self, setup_html):
        labels = re.findall(
            r'class="progress-step[^"]*" data-step="(\d)">\s*<div class="step-number">\d</div>\s*<span[^>]*>([^<]+)</span>',
            setup_html,
        )

        assert labels == [("1", "Server type"), ("2", "Connect"), ("3", "Files"), ("4", "Hardware"), ("5", "Try it")]

    def test_skip_lives_inside_the_step_one_card_as_a_secondary_button(self, setup_html):
        step1 = setup_html[setup_html.index('data-step="1">\n') : setup_html.index("<!-- Step 2")]

        button = re.search(r'<button[^>]*id="skipSetupBtn"[^>]*>', step1).group(0)
        assert "btn-outline-secondary" in button
        assert "Skip for now" in step1
        assert step1.index("setup-card-footer") < step1.index('id="skipSetupBtn"')

    @pytest.mark.parametrize("vendor", ["plex", "emby", "jellyfin"])
    def test_vendor_cards_are_neutral_buttons_when_page_renders(self, setup_html, vendor):
        button = re.search(rf'<button[^>]*data-vendor="{vendor}"[^>]*>', setup_html).group(0)

        assert "wizard-vendor-btn" in button
        assert "btn-outline" not in button

    def test_make_previews_is_the_primary_amber_button(self, setup_html):
        button = re.search(r'<button[^>]*id="tryStart"[^>]*>', setup_html).group(0)

        assert "btn-primary" in button
        assert "btn-success" not in button

    def test_every_wizard_control_id_survives_the_redesign(self, setup_html):
        ids = [
            *(f"step{n}Back" for n in range(2, 5)),
            *(f"step{n}Next" for n in range(1, 5)),
            "tryStart",
            "setupToDashboard",
            "step3LibraryGrid",
            "fileCheckRows",
            "fileCheckAgain",
            "gpuRescanBtn",
            "vendorPickerBackBtn",
            "manualPlexTestBtn",
            "serverUrlApply",
            "wizardPlexConfigFolder",
            "wizardPlexConfigFolderBrowseBtn",
            "setupAddPathMappingBtn",
            "setupCheckFile",
            "setupSamplePath",
            "setupAddExcludePathBtn",
            "libraryGrid",
            "librariesCard",
        ]

        missing = [i for i in ids if f'id="{i}"' not in setup_html]
        assert missing == []

    def test_path_mappings_excludes_and_the_path_check_sit_in_the_advanced_disclosure(self, setup_html):
        opens = setup_html.index('id="setupAdvancedDetails"')
        advanced = setup_html[opens : setup_html.index("</details>", opens)]

        for control in ("setupAddPathMappingBtn", "setupAddExcludePathBtn", "setupCheckFile"):
            assert f'id="{control}"' in advanced
        assert setup_html.index('id="fileCheckRows"') < opens

    def test_slim_top_bar_has_sign_out_and_theme_buttons(self, setup_html):
        assert 'id="setupLogoutBtn"' in setup_html
        assert 'id="setupThemeBtn"' in setup_html
