"""The docs site's search recovers when its index fails to load."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from playwright.sync_api import Page, expect

pytestmark = pytest.mark.e2e
SCRIPT = (Path(__file__).parents[2] / "docs/assets/js/site.js").read_text(encoding="utf-8")
INDEX = json.dumps([{"title": "Webhooks", "url": "/guides/#webhooks", "description": "", "content": "Sonarr webhooks"}])
MARKUP = """<body data-search-index="/search.json"><button id="search-open">Search</button>
<dialog id="search-dialog"><input id="search-input"><button id="search-close">Close</button>
<span id="search-status"></span><ul id="search-results"></ul></dialog><script src="/site.js"></script></body>"""
FAILED = "Couldn't load search. Check your connection and try again."


def open_docs(page: Page, answer: dict) -> list[str]:
    """Serve a tiny docs page whose search.json answers with `answer`; return the index requests as they come."""
    asked: list[str] = []

    def serve(route) -> None:
        url = route.request.url
        if url.endswith("/search.json"):
            asked.append(url)
            route.fulfill(content_type="application/json", **answer)
        elif url.endswith("/site.js"):
            route.fulfill(content_type="text/javascript; charset=utf-8", body=SCRIPT)
        else:
            route.fulfill(content_type="text/html; charset=utf-8", body=MARKUP)

    page.route("**/*", serve)
    page.goto("https://mediapreviewgenerator.dev/")
    page.locator("#search-open").click()
    return asked


@pytest.mark.parametrize(
    "answer",
    [
        {"status": 500, "body": "<html>down</html>"},
        {"status": 500, "body": '{"error": "down"}'},
        {"status": 200, "body": "<html>sign in</html>"},
    ],
    ids=["error page", "json error", "not json"],
)
def test_a_failed_index_is_reported_and_asked_for_again(page: Page, answer: dict) -> None:
    open_docs(page, answer)
    page.locator("#search-input").fill("webhooks")
    expect(page.locator("#search-results")).to_have_text(FAILED)
    expect(page.locator("#search-status")).to_have_text(FAILED)

    answer.update(status=200, body=INDEX)
    page.locator("#search-input").fill("webhook")
    expect(page.locator("#search-results strong")).to_have_text("Webhooks")


def test_a_loaded_index_is_asked_for_once(page: Page) -> None:
    asked = open_docs(page, {"status": 200, "body": INDEX})
    page.locator("#search-input").press_sequentially("webhooks")
    expect(page.locator("#search-results strong")).to_have_text("Webhooks")
    assert len(asked) == 1
