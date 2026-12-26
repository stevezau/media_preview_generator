"""Notification bell cards, toasts, the info dialog and the confirm dialog."""

from __future__ import annotations

import pytest
from playwright.sync_api import expect

from ._helpers import expect_modal_shown, watch_modal_shown
from ._overlays import _open_start

pytestmark = pytest.mark.e2e


class TestNotificationsToastsAndInfo:
    def test_bell_shows_severity_cards_and_the_dismiss_rules(self, overlay_page) -> None:
        page, _ = overlay_page
        page.set_viewport_size({"width": 1440, "height": 900})
        expect(page.locator("#notificationBellBadge")).to_have_text("2")
        page.locator("#notificationBellBtn").click()
        warning = page.locator('.notification-entry[data-notification-id="vk"]')
        expect(warning).to_have_class(__import__("re").compile("ov-nt-warning"))
        expect(page.locator('.notification-entry[data-notification-id="mnt"]')).to_have_class(
            __import__("re").compile("ov-nt-error")
        )
        warning.get_by_text("Show details").click()
        expect(warning.get_by_text("Copy diagnostic bundle")).to_be_visible()
        expect(warning.get_by_role("button", name="Dismiss permanently")).to_be_visible()
        expect(
            page.locator('.notification-entry[data-notification-id="mnt"]').get_by_role(
                "button", name="Dismiss permanently"
            )
        ).to_have_count(0)
        # A session-only card still offers Dismiss.
        expect(
            page.locator('.notification-entry[data-notification-id="mnt"]').get_by_role(
                "button", name="Dismiss", exact=True
            )
        ).to_be_visible()
        expect(page.locator("#notificationResetBtn")).to_have_text("Restore dismissed")

    def test_the_bell_cards_fit_the_phone_menu(self, overlay_page) -> None:
        page, _ = overlay_page
        page.set_viewport_size({"width": 390, "height": 800})
        page.locator(".navbar-toggler").click()
        page.locator("#notificationBellBtn").click()
        card = page.locator('.notification-entry[data-notification-id="mnt"]')
        expect(card).to_be_visible()

        edges = "el => { const r = el.getBoundingClientRect(); return [r.left, r.right]; }"
        # The menu slides in: wait for it to stop before measuring.
        page.wait_for_function("() => document.getElementById('navbarNav').getBoundingClientRect().right <= 390.5")
        menu, shown = page.locator("#navbarNav").evaluate(edges), card.evaluate(edges)

        assert menu[0] <= shown[0] < shown[1] <= menu[1]

    def test_toasts_stack_up_to_three_and_errors_stay_until_closed(self, overlay_page) -> None:
        page, _ = overlay_page
        page.clock.install()
        page.evaluate(
            "() => { showToast('One', 'first', 'success'); showToast('Two', 'second', 'danger');"
            " showToast('Three', 'third', 'warning'); showToast('Four', 'fourth', 'info'); }"
        )
        expect(page.locator(".toast-container .toast.show")).to_have_count(3)
        expect(page.locator("#toastTitle")).to_have_text("Four")
        expect(page.locator(".toast-container .toast[data-type='danger']")).to_have_count(1)
        page.clock.run_for(6000)
        expect(page.locator(".toast-container .toast[data-type='danger']")).to_be_visible()
        expect(page.locator("#toastNotification")).to_be_hidden()

    def test_info_dialog_opens_closes_and_returns_focus_to_the_icon(self, overlay_page) -> None:
        page, _ = overlay_page
        _open_start(page)
        info = page.locator("#jobKindMarkersInfo")
        info.focus()
        watch_modal_shown(page, "globalInfoModal")
        page.keyboard.press("Enter")
        expect_modal_shown(page, "globalInfoModal")
        expect(page.locator("#globalInfoTitle")).to_have_text("Intro & Credits job")
        page.keyboard.press("Escape")
        expect(page.locator("#globalInfoModal")).to_be_hidden()
        expect(info).to_be_focused()

    def test_confirm_focuses_cancel_for_danger_and_resolves_false_on_escape(self, overlay_page) -> None:
        page, _ = overlay_page
        page.evaluate(
            "() => { window._answer = null; appConfirm('Delete it?', {title: 'Delete', confirmText: 'Delete'})"
            ".then(v => { window._answer = v; }); }"
        )
        expect(page.locator("#appConfirmModal")).to_be_visible()
        expect(page.locator("#appConfirmModalCancelBtn")).to_be_focused()
        expect(page.locator("#appConfirmModalOkBtn")).to_have_text("Delete")
        expect(page.locator("#appConfirmModalIconTile")).to_have_attribute("data-variant", "danger")
        page.keyboard.press("Escape")
        page.wait_for_function("window._answer === false")

    def test_a_question_answered_while_it_still_opens_closes(self, overlay_page) -> None:
        page, _ = overlay_page
        page.evaluate(
            "() => { appConfirm('Quick?').then(v => { window._answer = v; });"
            " document.getElementById('appConfirmModalOkBtn').click(); }"
        )
        page.wait_for_function("window._answer === true")
        expect(page.locator("#appConfirmModal")).to_be_hidden()
        expect(page.locator(".modal-backdrop")).to_have_count(0)

    def test_a_question_asked_while_the_last_one_still_closes_gets_its_own_answer(self, overlay_page) -> None:
        page, _ = overlay_page
        watch_modal_shown(page, "appConfirmModal")
        page.evaluate("() => { appConfirm('First?').then(v => { window._first = v; }); }")
        expect_modal_shown(page, "appConfirmModal")
        watch_modal_shown(page, "appConfirmModal")
        page.evaluate(
            "() => { document.getElementById('appConfirmModalCancelBtn').click();"
            " appConfirm('Second?', { confirmText: 'Yes' }).then(v => { window._second = v; }); }"
        )
        expect_modal_shown(page, "appConfirmModal")
        assert page.evaluate("[window._first, window._second]") == [False, None]

        page.locator("#appConfirmModalOkBtn").click()
        page.wait_for_function("window._second === true")
        expect(page.locator("#appConfirmModal")).to_be_hidden()
