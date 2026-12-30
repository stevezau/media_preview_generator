"""Sign out on a busy app: one of the Dashboard's requests is answered after the sign-out."""

import re
from threading import Event

import pytest
from flask import request
from playwright.sync_api import Page, expect

from tests.e2e._helpers import serve_flask, sign_in

WAIT_S = 10


@pytest.mark.e2e
def test_a_late_answer_does_not_sign_the_browser_back_in(page: Page, served_app, signed_in_client) -> None:
    asked, signed_out, late_answer_sent = Event(), Event(), Event()

    @served_app.before_request
    def _hold_back() -> None:
        # The late answer arrives between the sign-out and the sign-in page, which a busy app is slow to send.
        if request.path == "/api/worker-groups" and not asked.is_set():
            asked.set()
            assert signed_out.wait(WAIT_S)
        elif request.path == "/login":
            assert late_answer_sent.wait(WAIT_S)

    with serve_flask(served_app) as url:
        sign_in(page, served_app, signed_in_client, url)
        page.on("response", lambda answer: late_answer_sent.set() if "/api/worker-groups" in answer.url else None)
        page.on("response", lambda answer: signed_out.set() if answer.url.endswith("/logout") else None)
        # Other requests refused after the sign-out can send the page to /login themselves, cutting the sign-out short.
        page.route(re.compile(r"/api/(?!worker-groups)"), lambda route: route.abort())
        page.goto(url, wait_until="commit")
        assert asked.wait(WAIT_S)
        page.evaluate("() => document.getElementById('navLogoutBtn').form.submit()")
        expect(page).to_have_url(f"{url}/login", timeout=30_000)
        expect(page.locator("#token")).to_be_visible()

        page.reload()

        expect(page.locator("#token")).to_be_visible()
        assert page.url == f"{url}/login"
