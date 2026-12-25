"""E2E tests for wizard step 5: token enforcement.

Regressions covered (force-token-change pass, commit 96a92e5):

* Both fields required → blank submit shows "Set a new access token".
* New token <8 chars → "at least 8 characters".
* Mismatched → "The access tokens do not match".
* Same-as-current (server returns 400) → surfaces "different from the current".
* Valid + matching → POST fires, redirect to `/`.
* env-controlled → form hidden, env-notice shown, Finish proceeds.
"""

from __future__ import annotations

import pytest
from playwright.sync_api import Page, Route, expect

from ._helpers import drive_wizard_to
from ._mocks import (
    WizardMocks,
    _fulfill_json,
    capture_setup_set_token,
    mock_setup_token_info,
    mock_wizard,
)


@pytest.fixture
def step5_page(wizard_page: Page, app_url_wizard: str) -> tuple[Page, WizardMocks]:
    """Common wizard mocks + walk to step 5 with env_controlled=false."""
    mocks = mock_wizard(wizard_page)
    drive_wizard_to(wizard_page, app_url_wizard, 5)
    return wizard_page, mocks


@pytest.mark.e2e
class TestStep5TokenEnforcement:
    def test_blank_submit_shows_required_error(self, step5_page: tuple[Page, WizardMocks]) -> None:
        page, _ = step5_page
        page.locator("#finishSetup").click()
        expect(page.locator("#tokenError")).to_be_visible()
        expect(page.locator("#tokenError")).to_contain_text("Set a new access token")

    def test_too_short_shows_length_error(self, step5_page: tuple[Page, WizardMocks]) -> None:
        page, _ = step5_page
        page.locator("#newToken").fill("short")
        page.locator("#confirmToken").fill("short")
        page.locator("#finishSetup").click()
        expect(page.locator("#tokenError")).to_contain_text("at least 8 characters")

    def test_mismatched_tokens_show_mismatch_error(self, step5_page: tuple[Page, WizardMocks]) -> None:
        page, _ = step5_page
        page.locator("#newToken").fill("validtoken1")
        page.locator("#confirmToken").fill("validtoken2")
        page.locator("#finishSetup").click()
        expect(page.locator("#tokenError")).to_contain_text("The access tokens do not match")

    def test_same_as_current_server_rejection_surfaces(self, step5_page: tuple[Page, WizardMocks]) -> None:
        page, _ = step5_page
        capture_setup_set_token(
            page,
            ok=False,
            error="New token must be different from the current one.",
        )
        page.locator("#newToken").fill("validtoken1")
        page.locator("#confirmToken").fill("validtoken1")
        page.locator("#finishSetup").click()
        expect(page.locator("#tokenError")).to_contain_text("different from the current")

    def test_finishing_again_after_a_failure_does_not_set_the_token_twice(
        self, step5_page: tuple[Page, WizardMocks]
    ) -> None:
        page, mocks = step5_page
        finishes: list[bool] = []

        def fail(route: Route) -> None:
            finishes.append(True)
            _fulfill_json(route, {"error": "boom"}, status=500)

        page.route("**/api/setup/complete", fail)
        page.locator("#newToken").fill("brand-new-token-1")
        page.locator("#confirmToken").fill("brand-new-token-1")
        page.locator("#finishSetup").click()
        expect(page.locator("#tokenError")).to_contain_text("boom")

        with page.expect_response("**/api/setup/complete"):
            page.locator("#finishSetup").click()

        assert (len(mocks.tokens), len(finishes)) == (1, 2)

    def test_valid_token_posts_and_redirects(self, step5_page: tuple[Page, WizardMocks]) -> None:
        page, mocks = step5_page
        page.locator("#newToken").fill("brand-new-token-1")
        page.locator("#confirmToken").fill("brand-new-token-1")
        page.locator("#finishSetup").click()
        # Wait for the token POST to land + the complete POST to fire.
        page.wait_for_url("**/", timeout=5000)
        assert [t["token"] for t in mocks.tokens] == ["brand-new-token-1"]
        assert mocks.completed, "POST /api/setup/complete never fired"


@pytest.mark.e2e
class TestChosenToken:
    def test_finishing_with_blank_fields_keeps_the_token(self, wizard_page: Page, app_url_wizard: str) -> None:
        mocks = mock_wizard(wizard_page)
        mock_setup_token_info(wizard_page, generated=False)
        drive_wizard_to(wizard_page, app_url_wizard, 5)
        expect(wizard_page.locator("#tokenLead")).to_contain_text("Leave both fields blank to keep it")

        wizard_page.locator("#finishSetup").click()

        wizard_page.wait_for_url("**/", timeout=5000)
        assert mocks.tokens == []
        assert mocks.completed


@pytest.mark.e2e
class TestEnvControlledToken:
    def test_env_controlled_hides_form_and_proceeds_without_token_post(
        self, wizard_page: Page, app_url_wizard: str
    ) -> None:
        mocks = mock_wizard(wizard_page, env_controlled=True)
        drive_wizard_to(wizard_page, app_url_wizard, 5)

        # Env notice visible, custom form hidden.
        expect(wizard_page.locator("#tokenEnvNotice")).to_be_visible()
        expect(wizard_page.locator("#customTokenSection")).to_be_hidden()

        wizard_page.locator("#finishSetup").click()
        wizard_page.wait_for_url("**/", timeout=5000)
        assert not mocks.tokens, "set-token should NOT have been called when env-controlled"
        assert mocks.completed, "complete should fire even when env-controlled"
