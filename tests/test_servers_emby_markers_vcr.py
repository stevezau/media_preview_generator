"""Cassette-backed contract tests for the Emby Bridge markers routes and Emby's chapter read (see tests/cassettes/README.md).

Re-record against an Emby 4.10 with the Media Preview Bridge for Emby plugin installed (see
tests/cassettes/README.md, "Cassettes recorded on servers of your own"). The plugin catalog read (``bridge_catalog_listed``) isn't recorded: Emby's
``/Packages`` answer is the whole public catalog (1.4 MB); tests/test_servers_emby_bridge.py covers its shape.
"""

from __future__ import annotations

import os

import pytest

from media_preview_generator.markers.sources.server_markers import read_server_markers
from media_preview_generator.servers import EmbyServer, Library, ServerConfig, ServerType
from media_preview_generator.servers import emby as emby_module
from tests.helpers import cassettes

# Not every_recorded_request_sent: the store round trip's cassette holds one request the client no longer makes.
fatal_cassette_miss = cassettes.fatal_cassette_miss
pytestmark = [cassettes.VCR_MATCHING_BODIES, pytest.mark.usefixtures("fatal_cassette_miss")]


@pytest.fixture(autouse=True)
def _forget_cached_pings():
    """The Bridge ping and catalog answers are module state, kept per server URL: never across tests."""
    emby_module.clear_catalog_cache()
    yield
    emby_module.clear_catalog_cache()


SYNTH_SEASON = "/media/synth-chapters/Synth Chapters (2021)/Season 01"
# S01E02: one version on both lab Embys (Emby 4.10 groups S01E01 with its "- Extended" copy of another length).
SYNTH_E02 = f"{SYNTH_SEASON}/Synth Chapters (2021) - S01E02.webm"
SYNTH_E02_SIZE = 6_441_241  # bytes of that file (synth_chapters.sh output)
SYNTH_E01 = f"{SYNTH_SEASON}/Synth Chapters (2021) - S01E01.webm"
SYNTH_E01_EXTENDED = f"{SYNTH_SEASON}/Synth Chapters (2021) - S01E01 - Extended.webm"


def _emby_lab(*, per_user: bool) -> EmbyServer:
    # The per-user item route answers a single item (never collapsed by the cassette scrubber, unlike an ``Items``
    # list without paths); the recorded user id is scrubbed to FAKE_USER_ID, which replay then sends.
    auth = {"method": "api_key", "api_key": os.environ.get("EMBY_TOKEN", "fake-token")}
    if per_user:
        auth["user_id"] = os.environ.get("EMBY_USER_ID", "FAKE_USER_ID")
    return EmbyServer(
        ServerConfig(
            id="emby-vcr-markers",
            type=ServerType.EMBY,
            name="Emby VCR",
            enabled=True,
            url=os.environ.get("EMBY_URL", "http://fake-emby.local:8096"),
            auth=auth,
            verify_ssl=False,
            libraries=[Library(id="1", name="Synth Chapters", remote_paths=("/media/synth-chapters",), enabled=True)],
        )
    )


@pytest.fixture
def emby_lab():
    return _emby_lab(per_user=True)


class TestEmbyBridgeMarkersContract:
    def test_ping_access_store_show_delete(self, emby_lab):
        assert emby_lab.get_bridge_info() == {"installed": True, "version": "1.0.0.0", "features": ["markers"]}
        assert emby_lab.get_bridge_markers_access() == "ok"
        item_id = emby_lab._uncached_resolve_remote_path_to_item_id(SYNTH_E02)
        assert item_id
        before = emby_lab.get_emby_marker_state(item_id)
        assert before is not None and before["intro_start_ticks"] is None  # this Emby holds none of ours
        size = SYNTH_E02_SIZE
        resp = emby_lab.put_emby_markers(
            item_id,
            intro_start_ticks=100_000_000,
            intro_end_ticks=400_000_000,
            credits_start_ticks=1_000_000_000,
            file_size=size,
            replace_own=True,
        )
        body = resp.json()
        assert resp.status_code == 200 and body["Stored"] == 3 and body["Stale"] is False
        assert (body["IntroStartTicks"], body["IntroEndTicks"], body["CreditsStartTicks"], body["FileSize"]) == (
            100_000_000,
            400_000_000,
            1_000_000_000,
            size,
        )
        state = emby_lab.get_emby_marker_state(item_id)
        assert state == {
            **emby_module.NOTHING_STORED,
            "intro_start_ticks": 100_000_000,
            "intro_end_ticks": 400_000_000,
            "credits_start_ticks": 1_000_000_000,
            "file_size": size,
        }
        rows = emby_lab.get_chapter_markers(item_id)
        kinds = {(r["marker_type"], r["start_ms"], r["name"]) for r in rows}
        assert {
            ("IntroStart", 10_000, "Intro"),
            ("IntroEnd", 40_000, "Intro End"),
            ("CreditsStart", 100_000, "Credits"),
        } <= kinds
        assert any(r["marker_type"] == "Chapter" for r in rows)  # the file's own chapters stay
        deleted = emby_lab.delete_emby_markers(item_id)
        assert deleted.status_code == 200 and deleted.json()["Stored"] == 0
        after = emby_lab.get_emby_marker_state(item_id)
        # Emby leaves null fields out of the answer: nothing stored reads as None everywhere.
        assert after == emby_module.NOTHING_STORED
        assert not [r for r in emby_lab.get_chapter_markers(item_id) if r["marker_type"] != "Chapter"]

    def test_unknown_item_is_not_found(self, emby_lab):
        assert emby_lab.get_emby_marker_state("999999999998") is None
        resp = emby_lab.put_emby_markers(
            "999999999998",
            intro_start_ticks=1,
            intro_end_ticks=2,
            credits_start_ticks=None,
            file_size=None,
            replace_own=False,
        )
        assert resp.status_code == 200 and resp.json() == {
            "Id": "999999999998",
            "Found": False,
            "Error": "item not found",
            "Stale": False,
            "Stored": 0,
        }


class TestEmbyPremiereRegistrationContract:
    """The Intro & Credits tab's Emby Premiere note reads ``GET /Registrations/dvr``: this Emby has no Premiere key."""

    def test_a_server_without_a_premiere_key_is_not_registered(self):
        emby_module.clear_catalog_cache()  # the answer is kept per server URL for an hour
        try:
            assert _emby_lab(per_user=False).intro_skip_registered() is False
        finally:
            emby_module.clear_catalog_cache()


class TestEmbyItemMissingContract:
    """Check servers' read-back of an item Emby deleted: the chapter read fails, then Emby confirms the id is gone."""

    UNKNOWN_ITEM = "999999999997"

    @pytest.mark.parametrize("per_user", [False, True], ids=["api-key", "per-user"])
    def test_an_id_emby_doesnt_have_is_missing(self, per_user):
        emby = _emby_lab(per_user=per_user)
        assert emby.get_chapter_markers(self.UNKNOWN_ITEM) is None
        assert emby.item_missing(self.UNKNOWN_ITEM) is True

    def test_an_item_emby_has_is_not_missing(self, emby_lab):
        item_id = emby_lab._uncached_resolve_remote_path_to_item_id(SYNTH_E02)
        assert item_id
        assert emby_lab.item_missing(item_id) is False


class TestEmbyVersionsContract:
    @pytest.mark.parametrize("per_user", [False, True], ids=["api-key", "per-user"])
    def test_a_grouped_item_lists_every_version_with_its_own_item(self, per_user):
        # Emby groups S01E01 with its Extended cut. With an API key the other version shows only because the read asks
        # for AlternateMediaSources; each source names the item that version is.
        emby = _emby_lab(per_user=per_user)
        episode = emby._uncached_resolve_remote_path_to_item_id(SYNTH_E01)
        extended = emby._uncached_resolve_remote_path_to_item_id(SYNTH_E01_EXTENDED)
        assert episode and extended and episode != extended
        for item_id in (episode, extended):
            answer = emby.get_chapters_and_versions(item_id)
            assert answer is not None
            chapters, versions = answer
            assert sorted(versions) == sorted([(SYNTH_E01, episode), (SYNTH_E01_EXTENDED, extended)])
            assert [r["marker_type"] for r in chapters if r["marker_type"] != "Chapter"] == []  # nothing of ours
            assert chapters  # each version's own chapter rows (the synth files carry some)


def _emby_without_bridge() -> EmbyServer:
    """An Emby 4.9 with the Bridge plugin's DLL moved aside (see tests/cassettes/README.md)."""
    return EmbyServer(
        ServerConfig(
            id="emby-vcr-no-bridge",
            type=ServerType.EMBY,
            name="Emby without the Bridge",
            enabled=True,
            url=os.environ.get("EMBY49_URL", "http://fake-emby49.local:8096"),
            auth={
                "method": "api_key",
                "api_key": os.environ.get("EMBY49_TOKEN", "fake-token"),
                "user_id": os.environ.get("EMBY49_USER_ID", "FAKE_USER_ID"),
            },
            verify_ssl=False,
            libraries=[Library(id="1", name="Synth Chapters", remote_paths=("/media/synth-chapters",), enabled=True)],
        )
    )


class TestEmbyWithoutTheBridgeContract:
    """What an Emby with no markers route answers: the two 404s the reader reads as "nothing there is ours".

    The Ping's answer is pinned here because the reader falls back to it whenever the store read gives anything but
    the plugin's JSON (a proxy's 502 or HTML page, a 401 on an unrouted path); a bare Emby answers 404, which the
    client itself already reads as an empty store, so those other answers stay unit-tested.
    """

    def test_the_ping_says_not_installed_and_the_markers_route_is_404(self):
        emby = _emby_without_bridge()
        assert emby.get_bridge_info() == {"installed": False, "version": None, "features": []}
        item_id = emby._uncached_resolve_remote_path_to_item_id(SYNTH_E02)
        assert item_id
        assert emby.get_emby_marker_state(item_id) is None
        assert emby.get_emby_marker_state(item_id, missing_route_is_empty=True) == emby_module.NOTHING_STORED

    def test_its_markers_are_still_evidence(self):
        # The rows the plugin wrote before it was removed stay in Emby, and now count as Emby's own:
        # what matters here is that they don't vanish from the evidence because the store answers 404.
        emby = _emby_without_bridge()
        item_id = emby._uncached_resolve_remote_path_to_item_id(SYNTH_E02)
        found = read_server_markers(emby, emby._config, item_id)
        assert found is not None
        assert [(c.type.value, c.start_ms, c.end_ms) for c in found] == [
            ("intro", 17_000, 47_000),
            ("credits", 100_000, None),
        ]
