"""A plex.tv account for webhook tests."""

from __future__ import annotations

from plexapi.exceptions import BadRequest


class FakeAccount:
    """Keeps the webhook list the way plexapi does: ``deleteWebhook`` needs the exact stored text."""

    def __init__(self) -> None:
        self.urls: list[str] = []
        self.subscriptionActive: bool | None = True
        self.errors: dict[str, Exception] = {}
        self.added: list[str] = []

    def _fail(self, call: str) -> None:
        if call in self.errors:
            raise self.errors[call]

    def webhooks(self) -> list[str]:
        self._fail("webhooks")
        return list(self.urls)

    def addWebhook(self, url: str) -> None:
        self._fail("add")
        self.added.append(url)
        self.urls.append(url)

    def deleteWebhook(self, url: str) -> None:
        self._fail("delete")
        if url not in self.urls:
            raise BadRequest(f"Webhook does not exist: {url}")
        self.urls.remove(url)
