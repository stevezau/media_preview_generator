"""How the Inspector asks servers: one hung server costs only its own row, and never a healthy server's thread."""

from __future__ import annotations

import threading
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock
from xml.etree import ElementTree as ET

import pytest

from media_preview_generator.inspector import lookups
from media_preview_generator.inspector.lookups import NoAnswer, PlexFileError, ask_each, plex_file
from media_preview_generator.servers.base import ServerConfig, ServerType
from media_preview_generator.servers.ownership import OwnershipMatch


def _cfg(sid: str, **kwargs) -> ServerConfig:
    return ServerConfig(id=sid, type=ServerType.PLEX, name=sid, enabled=True, url="http://x", auth={}, **kwargs)


class _Server:
    """A server whose answers can be held back, and which counts how often it was asked."""

    def __init__(self) -> None:
        self.asked = 0
        self.started = threading.Event()
        self.answers = threading.Event()
        self.answers.set()
        self.error: Exception | None = None

    def ask(self) -> dict:
        self.asked += 1
        self.started.set()
        assert self.answers.wait(10)
        if self.error is not None:
            raise self.error
        return {"answered": True}


def _ask(*servers: tuple[str, _Server], timeout_s: float = 5.0, needs_server=lambda cfg: True) -> list[dict]:
    return ask_each(
        [(_cfg(sid), server, []) for sid, server in servers],
        lambda cfg, server, matches: {"id": cfg.id, **server.ask()},
        no_answer=lambda cfg, why: {"id": cfg.id, "why": why},
        what="test",
        needs_server=needs_server,
        timeout_s=timeout_s,
    )


@pytest.fixture(autouse=True)
def pool(monkeypatch):
    """A pool of one thread, so one hung lookup fills it; nobody is resting."""
    with ThreadPoolExecutor(max_workers=1) as executor:
        monkeypatch.setattr(lookups, "_POOL", executor)
        monkeypatch.setattr(lookups, "_silent", {})
        yield executor


@pytest.fixture
def hung():
    server = _Server()
    server.answers.clear()
    yield server
    server.answers.set()


class TestAskEach:
    def test_rows_come_in_the_owners_order(self):
        assert _ask(("a", _Server()), ("b", _Server())) == [
            {"id": "a", "answered": True},
            {"id": "b", "answered": True},
        ]

    def test_a_server_that_raises_costs_its_own_row_and_is_asked_again(self):
        broken = _Server()
        broken.error = TimeoutError("the request itself timed out")

        assert _ask(("a", broken), ("b", _Server())) == [
            {"id": "a", "why": NoAnswer.FAILED},
            {"id": "b", "answered": True},
        ]
        broken.error = None
        assert _ask(("a", broken)) == [{"id": "a", "answered": True}]

    def test_a_server_that_raises_is_logged_with_its_message_and_traceback_but_no_token(self, loguru_caplog):
        broken = _Server()
        broken.error = KeyError("token=SECRET-1234")

        _ask(("Attic", broken))

        assert "Inspector: test lookup on Attic failed: KeyError" in loguru_caplog.text
        assert "Traceback" in loguru_caplog.text and "in ask" in loguru_caplog.text
        assert "SECRET-1234" not in loguru_caplog.text

    def test_a_server_that_hangs_rests_for_as_long_as_its_lookup_runs(self, hung, pool, monkeypatch):
        monkeypatch.setattr(lookups, "REST_S", 0.0)

        assert _ask(("a", hung), timeout_s=0.1) == [{"id": "a", "why": NoAnswer.TIMED_OUT}]
        # Its rest time is over, but the lookup still holds a thread: a second one would only hold another.
        assert _ask(("a", hung), timeout_s=0.1) == [{"id": "a", "why": NoAnswer.RESTING}]
        assert hung.asked == 1

        hung.answers.set()
        pool.submit(lambda: None).result(timeout=10)  # the pool's one thread is free again: that lookup has ended
        assert _ask(("a", hung)) == [{"id": "a", "answered": True}]
        assert hung.asked == 2

    def test_a_server_that_hung_rests_for_a_while_after_its_lookup_ended(self, hung, pool):
        _ask(("a", hung), timeout_s=0.1)
        hung.answers.set()
        pool.submit(lambda: None).result(timeout=10)

        assert _ask(("a", hung)) == [{"id": "a", "why": NoAnswer.RESTING}]
        assert hung.asked == 1

    def test_a_lookup_that_never_started_does_not_rest_its_server(self, hung):
        healthy = _Server()

        rows = _ask(("hung", hung), ("healthy", healthy), timeout_s=0.1)

        assert rows == [{"id": "hung", "why": NoAnswer.TIMED_OUT}, {"id": "healthy", "why": NoAnswer.TIMED_OUT}]
        assert healthy.asked == 0
        assert lookups.is_resting("hung")
        assert not lookups.is_resting("healthy")
        hung.answers.set()
        assert _ask(("healthy", healthy)) == [{"id": "healthy", "answered": True}]

    def test_a_row_that_needs_no_server_never_waits_for_a_thread(self, hung):
        local = _Server()

        rows = _ask(("hung", hung), ("local", local), timeout_s=0.1, needs_server=lambda cfg: cfg.id == "hung")

        assert rows == [{"id": "hung", "why": NoAnswer.TIMED_OUT}, {"id": "local", "answered": True}]

    def test_a_row_that_needs_no_server_can_fail_alone(self):
        broken = _Server()
        broken.error = ValueError("bad width")

        assert _ask(("a", broken), needs_server=lambda cfg: False) == [{"id": "a", "why": NoAnswer.FAILED}]

    def test_an_answer_to_another_page_ends_the_rest(self, monkeypatch):
        slow, other_page = _Server(), _Server()
        other_page.answers.clear()
        slow.answers.clear()
        with ThreadPoolExecutor(max_workers=2) as two_threads, ThreadPoolExecutor(max_workers=1) as page:
            monkeypatch.setattr(lookups, "_POOL", two_threads)
            waiting = page.submit(_ask, ("a", other_page))
            assert other_page.started.wait(10)
            _ask(("a", slow), timeout_s=0.1)
            slow.answers.set()
            assert lookups.is_resting("a")

            other_page.answers.set()
            assert waiting.result(timeout=10) == [{"id": "a", "answered": True}]

        assert not lookups.is_resting("a")


PATH = "/media/tv/Café/Café - S01E01.mkv"
MAPPINGS = [{"remote_prefix": "/plex/tv", "local_prefix": "/media/tv"}]


def _plex(files: list[str], *, rating_keys: tuple[str, ...] = ("42",), listed: str | None = "42") -> MagicMock:
    root = ET.Element("MediaContainer")
    for key in rating_keys:
        video = ET.SubElement(root, "Video", ratingKey=key)
        for n, file in enumerate(files):
            media = ET.SubElement(video, "Media", id=str(n))
            ET.SubElement(media, "Part", id=str(n), file=file)
    server = MagicMock()
    server.resolve_remote_path_to_item_id.return_value = listed
    server._connect.return_value.query.return_value = root
    return server


class TestPlexFile:
    MATCHES = [OwnershipMatch("p", "7", "TV", "/media/tv"), OwnershipMatch("p", "9", "More TV", "/media/tv")]

    def _find(self, server, item_id=None):
        return plex_file(_cfg("p", path_mappings=MAPPINGS), server, PATH, self.MATCHES, item_id)

    @pytest.mark.parametrize("form", ["NFC", "NFD"])
    def test_only_the_parts_that_are_this_file_with_their_media(self, form):
        server = _plex(["/plex/tv/Other/x.mkv", unicodedata.normalize(form, "/plex/tv/Café/Café - S01E01.mkv")])

        found = self._find(server)

        assert found.item_id == "42"
        assert [(media.get("id"), part.get("id")) for media, part in found.parts] == [("1", "1")]
        server.resolve_remote_path_to_item_id.assert_called_once_with(PATH, library_ids=["7", "9"])

    @pytest.mark.parametrize("item_id", ["42", "/library/metadata/42"])
    def test_an_item_already_found_is_not_looked_up_again(self, item_id):
        server = _plex(["/plex/tv/Café/Café - S01E01.mkv"])

        assert self._find(server, item_id).item_id == "42"
        server.resolve_remote_path_to_item_id.assert_not_called()
        server._connect.return_value.query.assert_called_once_with("/library/metadata/42")

    @pytest.mark.parametrize(
        ("server", "reason"),
        [
            (_plex([], listed=None), "doesn't list this file yet"),
            (_plex([], listed="com.plex/../../x?y"), "doesn't list this file yet"),
            (_plex([PATH], rating_keys=("99",)), "no single item"),
            (_plex([PATH], rating_keys=("42", "42")), "no single item"),
            (_plex(["/plex/tv/Other/Café - S01E01.mkv"]), "exact matching file part"),
        ],
        ids=["not-listed", "not-a-rating-key", "another-item", "two-items", "another-folder"],
    )
    def test_anything_but_this_exact_file_says_why(self, server, reason):
        with pytest.raises(PlexFileError, match=reason):
            self._find(server)
