"""Cassette-backed contract tests for ``JellyfinServer`` vendor-API calls.

Pins the URL contract for the Media Preview Bridge plugin's ``Trickplay/{itemId}`` registration (``width`` and
``intervalMs`` from the trickplay adapter's settings), the path lookup of a file it doesn't have, the connection test,
the library list, the path refresh and the read-back of a deleted item. A request that differs from the recording, or a
recorded one that isn't sent, fails the test.
"""

from __future__ import annotations

import os
import re

import pytest

from media_preview_generator.servers import JellyfinServer, Library, ServerConfig, ServerType
from tests.helpers import cassettes

fatal_cassette_miss = cassettes.fatal_cassette_miss
every_recorded_request_sent = cassettes.every_recorded_request_sent
pytestmark = [cassettes.VCR_MATCHING_BODIES, pytest.mark.usefixtures("every_recorded_request_sent")]

_MISS_PATH = "/data/Movies/MPG_Cassette_Sentinel_DoesNotExist_99999.mkv"
# Synthetic test movie indexed by ``tests/integration/up.sh``.
_HIT_LIBRARY_REMOTE_PATH = "/jf-media/Movies"
_HIT_PATH = f"{_HIT_LIBRARY_REMOTE_PATH}/Test Movie H264 (2024)/Test Movie H264 (2024).mkv"


@pytest.fixture
def jellyfin_under_test(set_frame_interval):
    url = os.environ.get("JELLYFIN_URL", "http://fake-jellyfin.local:8096")
    token = os.environ.get("JELLYFIN_TOKEN", "fake-token")
    user_id = os.environ.get("JELLYFIN_USER_ID", "")
    auth = {"method": "api_key", "api_key": token}
    if user_id:
        auth["user_id"] = user_id
    cfg = ServerConfig(
        id="jellyfin-vcr",
        type=ServerType.JELLYFIN,
        name="Jellyfin VCR",
        enabled=True,
        url=url,
        auth=auth,
        verify_ssl=False,
        libraries=[
            Library(id="f137a2dd21bbc1b99aa5c0f6bf02a805", name="Movies", remote_paths=("/data/Movies",), enabled=True),
        ],
        # Use non-default output settings so the L1 contract test
        # asserts the params reflect adapter config, not hardcoded
        # defaults.
        output={"adapter": "jellyfin_trickplay", "width": 480},
    )
    set_frame_interval(5)
    return JellyfinServer(cfg)


class TestJellyfinResolveOnePathContract:
    """A path no library holds: the plugin's ``ResolvePath`` is asked first, then the shared lookup."""

    def test_unknown_path_returns_none(self, jellyfin_under_test):
        assert jellyfin_under_test._uncached_resolve_remote_path_to_item_id(_MISS_PATH) is None


class TestJellyfinTrickplayRegistrationContract:
    """Contract pin: ``register_preview`` calls the plugin's
    ``POST /MediaPreviewBridge/Trickplay/{itemId}`` with ``width`` and
    ``intervalMs`` query params reflecting the trickplay adapter's
    configured values. The cassette records the EXACT request shape
    the plugin accepts.
    """

    def test_plugin_call_uses_adapter_width_and_interval(self, jellyfin_under_test, vcr):
        # Fake item_id: the plugin answers 404, then the refresh falls back. The cassette's first
        # request carries width/intervalMs/saveWithMedia, so replaying it proves the query shape.
        jellyfin_under_test.register_preview("MPG_FAKE_ITEM_ID_99999")
        jellyfin_under_test._trigger_item_refresh("MPG_FAKE_ITEM_ID_99999")
        assert vcr.play_count


class TestJellyfinConnectionContract:
    """Contract pin for ``JellyfinServer.test_connection``."""

    def test_connect_returns_identity_for_test_stack(self, jellyfin_under_test):
        result = jellyfin_under_test.test_connection()
        assert result.ok, f"connect failed: {result.message!r}"
        assert result.server_id, "test_connection must surface server_id from /System/Info"
        assert result.server_name, "test_connection must surface the server's name"
        assert re.match(r"\d+\.", result.version or ""), f"no version: {result.version!r}"


class TestJellyfinListLibrariesContract:
    """Contract pin for ``JellyfinServer.list_libraries``."""

    def test_lists_test_stack_movies_library(self, jellyfin_under_test):
        libs = jellyfin_under_test.list_libraries()
        assert libs, "test_stack must have at least one library"
        movies = [lib for lib in libs if any(p.startswith("/jf-media/Movies") for p in lib.remote_paths)]
        assert movies, (
            f"expected a Movies library at /jf-media/Movies; got {[(lib.id, lib.name, lib.remote_paths) for lib in libs]!r}"
        )
        assert movies[0].id
        assert movies[0].kind == "movies"


class TestJellyfinTriggerPathRefreshContract:
    """Contract pin for ``JellyfinServer._trigger_path_refresh``.

    Jellyfin's path-based scan-nudge is ``POST /Library/Media/Updated``
    with body
    ``{"Updates":[{"Path":"…","UpdateType":"Created"}]}``.
    Note: Jellyfin uses ``"Created"`` while Emby uses ``"Modified"``
    — this divergence exists because Jellyfin's library monitor
    semantics treat the path-nudge as a "new file appeared" event.
    A regression that drops to Emby's ``"Modified"`` value still
    works (Jellyfin accepts both) but the cassette pins the
    documented contract.

    Jellyfin answers 204 whatever the body says, so the recorded body is
    compared too.
    """

    def test_path_refresh_posts_library_media_updated(self, jellyfin_under_test, vcr):
        jellyfin_under_test._trigger_path_refresh(_HIT_PATH)
        assert vcr.play_count == 1


@pytest.fixture
def jellyfin_lab():
    """A Jellyfin 10.11 of your own; recording: tests/cassettes/README.md."""
    cfg = ServerConfig(
        id="jellyfin-vcr-lab",
        type=ServerType.JELLYFIN,
        name="Jellyfin VCR lab",
        enabled=True,
        url=os.environ.get("JELLYFIN_URL", "http://fake-jellyfin.local:8096"),
        auth={"method": "api_key", "api_key": os.environ.get("JELLYFIN_TOKEN", "fake-token")},
        verify_ssl=False,
        libraries=[Library(id="1", name="Synth Chapters", remote_paths=("/media/synth-chapters",), enabled=True)],
    )
    return JellyfinServer(cfg)


class TestJellyfinItemMissingContract:
    """Check servers' read-back of an item Jellyfin deleted: the segments read fails, then Jellyfin confirms it (an
    empty ``/Items?Ids=`` answer, then a 404 for the id itself)."""

    UNKNOWN_ITEM = "0badc0de0badc0de0badc0de0badc0de"
    SYNTH_E02 = "/media/synth-chapters/Synth Chapters (2021)/Season 01/Synth Chapters (2021) - S01E02.webm"

    SYNTH_MOVIE_720P = "/media/synth-movies/Synth Movie (2023)/Synth Movie (2023) - 720p.webm"

    def test_an_id_jellyfin_doesnt_have_is_missing(self, jellyfin_lab):
        assert jellyfin_lab.get_media_segments(self.UNKNOWN_ITEM) is None
        assert jellyfin_lab.item_missing(self.UNKNOWN_ITEM) is True

    def test_an_alternate_version_is_not_missing(self, jellyfin_lab):
        # Recorded against Jellyfin 12.0, which keeps the 720p file as an owned alternate version.
        alt = jellyfin_lab._uncached_resolve_remote_path_to_item_id(self.SYNTH_MOVIE_720P)
        assert alt
        # The premise: 12.0 leaves owned versions out of API-key item queries (10.11 lists them).
        assert jellyfin_lab._request("GET", "/Items", params={"Ids": alt}).json()["Items"] == []
        assert jellyfin_lab.item_missing(alt) is False

    def test_an_item_jellyfin_has_is_not_missing(self, jellyfin_lab):
        item_id = jellyfin_lab._uncached_resolve_remote_path_to_item_id(self.SYNTH_E02)
        assert item_id
        assert jellyfin_lab.item_missing(item_id) is False
