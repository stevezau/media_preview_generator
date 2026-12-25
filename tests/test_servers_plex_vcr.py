"""Cassette-backed contract tests for ``PlexServer`` vendor-API calls.

These tests replay recorded HTTP interactions against Plex's API so the
exact request shape (URL, query params, headers) and response shape
(status code, JSON structure) is verified — no mocking. Catches the
class of bug that the mock-based unit tests miss: vendor API contract
drift that's invisible when the mock returns canned data regardless of
what the SUT sent.

The lookups send ``type=<media type id>`` with ``file=<name>``: without ``type=`` Plex answers HTTP 500 and every
file reads as not in the library, which a mocked test that only looks for ``file=`` cannot see.

Recorded against the test stack: a lookup for a name no library holds, and a lookup, the bundle hash, the
connection test and the library list for the stack's synthetic movie.

Recording workflow — see ``tests/cassettes/README.md``. Default
mode is replay-only; cassettes are committed to the repo and run
without a live Plex.
"""

from __future__ import annotations

import os
import re

import pytest

from media_preview_generator.servers import PlexServer, ServerConfig, ServerType
from tests.helpers import cassettes

fatal_cassette_miss = cassettes.fatal_cassette_miss
every_recorded_request_sent = cassettes.every_recorded_request_sent
pytestmark = [
    cassettes.VCR_MATCHING_BODIES,
    pytest.mark.usefixtures("every_recorded_request_sent"),
    pytest.mark.real_plex_server,
]

# The lookup is by file name, and this name belongs to no real file.
_MISS_BASENAME = "MPG_Cassette_Sentinel_DoesNotExist_99999.mkv"


@pytest.fixture
def plex_server_under_test():
    """Construct a real :class:`PlexServer` for cassette recording / replay.

    During recording (``--record-mode=once``) the test hits the live
    server identified by ``VCR_PLEX_URL`` / ``VCR_PLEX_TOKEN`` env vars.
    During replay (default) those env vars are ignored — vcrpy
    intercepts the ``requests`` calls and serves the cassette body.
    """
    url = os.environ.get("VCR_PLEX_URL", "https://fake-plex.local:32400")
    token = os.environ.get("VCR_PLEX_TOKEN", "fake-token")
    cfg = ServerConfig(
        id="plex-vcr",
        type=ServerType.PLEX,
        name="Plex VCR",
        enabled=True,
        url=url,
        auth={"token": token, "method": "token"},
        verify_ssl=False,
        libraries=[],
        path_mappings=[],
    )
    return PlexServer(cfg)


# Synthetic test movie indexed by ``tests/integration/up.sh``. Path is
# fixed (not env-driven) so cassette replay doesn't depend on env vars.
_HIT_LIBRARY_REMOTE_PATH = "/media/Movies"
_HIT_BASENAME = "Test Movie H264 (2024).mkv"
_HIT_PATH = f"{_HIT_LIBRARY_REMOTE_PATH}/Test Movie H264 (2024)/{_HIT_BASENAME}"


class TestResolveOnePathContract:
    """Contract pins for ``PlexServer._resolve_one_path``: the exact URL Plex accepts, ``type=`` included."""

    def test_unknown_path_returns_none_via_file_filter(self, plex_server_under_test):
        """A basename that doesn't exist in any library returns
        ``None`` — and the recorded request URL must contain
        ``type=<id>&file=<encoded basename>``.

        Cassette pins:
        - ``GET /library/sections/{key}/all?type=1&file=...`` for the
          stack's one video section (Movies).
        - ``X-Plex-Token`` header (scrubbed in the cassette).
        - 200 OK with empty MediaContainer.

        Resolver returns ``None`` because no item matches.
        """
        rating_key = plex_server_under_test._resolve_one_path(f"/data/Movies/{_MISS_BASENAME}")
        assert rating_key is None, (
            f"MISS cassette must yield None — got ratingKey={rating_key!r}. "
            "If this fails after re-recording, Plex started returning a result for the "
            "sentinel filename — pick a more obscure basename."
        )

    def test_empty_path_short_circuits_without_calling_plex(self, plex_server_under_test):
        """Empty input must not produce any HTTP calls. No cassette
        interaction is needed (the function returns None before
        touching the network). vcrpy in replay mode allows this
        because no requests are made.
        """
        assert plex_server_under_test._resolve_one_path("") is None
        assert plex_server_under_test._resolve_one_path(None) is None  # type: ignore[arg-type]

    def test_known_path_resolves_to_rating_key(self, plex_server_under_test):
        """The test stack's synthetic movie resolves to its ratingKey with ``?type=&file=``.

        The cassette pins the URL Plex accepts and the reply's shape.
        """
        rating_key = plex_server_under_test._resolve_one_path(_HIT_PATH)
        assert rating_key and rating_key.isdigit(), (
            f"HIT cassette must yield a ratingKey for {_HIT_PATH!r} — got {rating_key!r}. "
            "If this fails on a fresh recording, the test stack's Movies library is "
            "empty — re-run ./tests/integration/up.sh"
        )


class TestGetBundleMetadataContract:
    """Contract pin for ``PlexServer.get_bundle_metadata``.

    It takes the bare ratingKey and requests ``/library/metadata/<key>/tree``; a full ``/library/metadata/<key>``
    path here would 404 and read as "not indexed". The reply carries ``<MetadataItem>`` → ``<MediaItem>`` →
    ``<MediaPart>`` with ``hash`` and ``file``.
    """

    def test_bundle_metadata_returns_hash_and_path_for_known_item(self, plex_server_under_test):
        # Resolve the test movie's ratingKey first via the same path
        # the SUT uses; this proves end-to-end the rating-key → bundle
        # chain is wired correctly.
        rating_key = plex_server_under_test._resolve_one_path(_HIT_PATH)
        assert rating_key, "Pre-condition: test stack must have the movie indexed"

        parts = plex_server_under_test.get_bundle_metadata(rating_key)
        assert parts, (
            f"HIT cassette must return at least one (hash, path) tuple for ratingKey {rating_key!r}; "
            f"got {parts!r}. Plex's /tree endpoint must return MediaPart attrs."
        )
        bundle_hash, remote_path = parts[0]
        # The reply also has a 16-digit openSubtitleHash.
        assert re.fullmatch(r"[0-9a-f]{40}", bundle_hash), f"bundle hash looks malformed: {bundle_hash!r}"
        assert remote_path == _HIT_PATH


class TestConnectionContract:
    """Contract pin for ``PlexServer.test_connection``.

    Probes ``GET /`` and parses the MediaContainer response for
    machineIdentifier, friendlyName, version. A regression that
    points at a different endpoint (e.g. ``/identity``, which Plex
    also serves but with a different shape) would silently lose
    the version + friendlyName fields. Cassette pins the URL +
    response shape simultaneously.
    """

    def test_connect_returns_identity_for_test_stack(self, plex_server_under_test):
        result = plex_server_under_test.test_connection()
        assert result.ok, f"connect failed: {result.message!r}"
        # ``server_id`` (machineIdentifier) is scrubbed to FAKE_PLEX_MID
        # in committed cassettes; assertion is on PRESENCE not value.
        assert result.server_id, "test_connection must surface server_id from MediaContainer"
        assert result.server_name, "test_connection must surface friendlyName"
        assert re.match(r"\d+\.", result.version or ""), f"no version: {result.version!r}"


class TestListLibrariesContract:
    """Contract pin for ``PlexServer.list_libraries``.

    Walks ``plex.library.sections`` (plexapi calls
    ``/library/sections``) and maps the Directory entries to our
    Library dataclass. A regression that drops the ``key`` or
    ``locations`` mapping shows up as missing libraries / wrong
    library ids in the dispatch — exactly the class of bug that
    causes "this file isn't owned by anyone" silent skips.
    """

    def test_lists_movies_library_from_test_stack(self, plex_server_under_test):
        libs = plex_server_under_test.list_libraries()
        assert libs, "test_stack must have at least one library"
        # The test stack mounts /media/Movies as a Plex Movies
        # section. Find it by name OR by the location prefix.
        movies = [
            lib for lib in libs if lib.name == "Movies" or any(p.startswith("/media/Movies") for p in lib.remote_paths)
        ]
        assert movies, f"expected a Movies library; got {[(lib.id, lib.name, lib.remote_paths) for lib in libs]!r}"
        assert movies[0].id, "library.id must be populated from Directory.key"
        assert movies[0].remote_paths, "library.remote_paths must be populated from Location entries"
        assert movies[0].kind == "movie"


# The ``/library/sections/{id}/refresh?path=`` request is pinned without a cassette in
# tests/test_plex_client.py: the cassette scrubber collapses the sections listing on replay,
# so a replayed scan never finds a library to refresh.
