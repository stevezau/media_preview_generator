"""Tests for the per-vendor processor implementations.

Locks down the contract that ``EmbyProcessor``, ``JellyfinProcessor``,
and ``PlexProcessor`` all satisfy the :class:`VendorProcessor`
protocol with mocked underlying :class:`MediaServer` clients. The
real HTTP layer is mocked at the ``MediaServer`` boundary so these
tests stay vendor-agnostic at the test layer too.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.processing._shared import LibrariesNotListedError
from media_preview_generator.processing.emby import EmbyProcessor
from media_preview_generator.processing.jellyfin import JellyfinProcessor
from media_preview_generator.processing.plex import PlexProcessor
from media_preview_generator.processing.registry import get_processor_for
from media_preview_generator.processing.types import ProcessableItem
from media_preview_generator.servers.base import Library, MediaItem, ServerConfig, ServerType


def _config(server_id: str, server_type: ServerType, *, mappings=None) -> ServerConfig:
    return ServerConfig(
        id=server_id,
        type=server_type,
        name=f"Test {server_type.value}",
        enabled=True,
        url="http://test",
        auth={"access_token": "tok"},
        path_mappings=mappings or [],
    )


# Shared library + items fixture data so every vendor test exercises the same shape.
_LIB = Library(id="lib-1", name="Movies", remote_paths=("/remote",), enabled=True)
_LIB_DISABLED = Library(id="lib-2", name="Disabled", remote_paths=("/x",), enabled=False)
_ITEMS = [
    MediaItem(id="m-1", library_id="lib-1", title="Movie One", remote_path="/remote/m1.mkv"),
    MediaItem(id="m-2", library_id="lib-1", title="Movie Two", remote_path="/remote/m2.mkv"),
]


class _ProcessorContractTests:
    """Behaviours every concrete VendorProcessor must satisfy.

    Concrete tests below pick up these methods by inheritance and
    supply the right (vendor, server_type, client_path_to_patch) fixture.
    """

    vendor: type  # subclass-specified
    server_type: ServerType
    client_class_path: str  # dotted path of the MediaServer subclass to patch

    @pytest.fixture
    def processor(self):
        return self.vendor()

    @pytest.fixture
    def mock_client(self):
        with patch(self.client_class_path) as klass:
            instance = MagicMock()
            klass.return_value = instance
            yield instance

    def test_registry_has_this_vendor(self):
        assert isinstance(get_processor_for(self.server_type), self.vendor)

    def test_list_canonical_paths_yields_per_item_with_path_mapping(self, processor, mock_client):
        mock_client.list_libraries.return_value = [_LIB]
        mock_client.list_items.return_value = iter(_ITEMS)
        cfg = _config(
            "srv-x",
            self.server_type,
            mappings=[{"remote_prefix": "/remote", "local_prefix": "/local"}],
        )
        items = list(processor.list_canonical_paths(cfg))
        assert len(items) == 2
        assert all(isinstance(i, ProcessableItem) for i in items)
        assert items[0].canonical_path == "/local/m1.mkv"
        assert items[0].server_id == "srv-x"
        assert items[0].item_id_by_server == {"srv-x": "m-1"}
        assert items[0].library_id == "lib-1"
        assert items[1].canonical_path == "/local/m2.mkv"

    def test_list_canonical_paths_carries_the_original_title(self, processor, mock_client):
        mock_client.list_libraries.return_value = [_LIB]
        mock_client.list_items.return_value = iter(
            [
                MediaItem(
                    id="m-1",
                    library_id="lib-1",
                    title="Ms. President",
                    remote_path="/remote/m1.mkv",
                    original_title="PREZIDENTKA",
                ),
                _ITEMS[1],
            ]
        )
        first, second = processor.list_canonical_paths(_config("srv-x", self.server_type))
        assert (first.original_title, second.original_title) == ("PREZIDENTKA", None)

    def test_list_canonical_paths_skips_disabled_libraries(self, processor, mock_client):
        mock_client.list_libraries.return_value = [_LIB_DISABLED]
        mock_client.list_items.return_value = iter([])
        cfg = _config("srv-x", self.server_type)
        assert list(processor.list_canonical_paths(cfg)) == []
        # Disabled lib never gets walked.
        mock_client.list_items.assert_not_called()

    def test_list_canonical_paths_filters_by_library_ids(self, processor, mock_client):
        other_lib = Library(id="lib-99", name="Other", remote_paths=("/o",), enabled=True)
        mock_client.list_libraries.return_value = [_LIB, other_lib]
        mock_client.list_items.return_value = iter(_ITEMS)
        cfg = _config("srv-x", self.server_type)
        list(processor.list_canonical_paths(cfg, library_ids=["lib-1"]))
        # Only lib-1 should have been walked.
        called_with = [c.args[0] for c in mock_client.list_items.call_args_list]
        assert called_with == ["lib-1"]

    def test_list_canonical_paths_honours_cancel_check(self, processor, mock_client):
        """A cancel between two items stops the walk and keeps what was already yielded."""
        mock_client.list_libraries.return_value = [_LIB]
        mock_client.list_items.return_value = iter(_ITEMS)
        cfg = _config("srv-x", self.server_type)
        # Asked once before the library, then once before each item.
        answers = iter([False, False, True])

        items = list(processor.list_canonical_paths(cfg, cancel_check=lambda: next(answers)))

        assert [item.item_id_by_server for item in items] == [{"srv-x": _ITEMS[0].id}]


class TestEmbyProcessor(_ProcessorContractTests):
    vendor = EmbyProcessor
    server_type = ServerType.EMBY
    client_class_path = "media_preview_generator.processing.emby.EmbyServer"


class TestJellyfinProcessor(_ProcessorContractTests):
    vendor = JellyfinProcessor
    server_type = ServerType.JELLYFIN
    client_class_path = "media_preview_generator.processing.jellyfin.JellyfinServer"


class TestPlexProcessor(_ProcessorContractTests):
    vendor = PlexProcessor
    server_type = ServerType.PLEX
    client_class_path = "media_preview_generator.processing.plex.PlexServer"


class TestEmbyishRecentlyAdded:
    """Both Emby and Jellyfin share the recently-added scan via the
    embyish helper; one combined test covers the path."""

    def test_within_lookback_iso_with_z_suffix(self):
        from datetime import datetime, timedelta

        from media_preview_generator.processing._embyish import _within_lookback

        now = datetime.now(UTC)
        cutoff = now - timedelta(hours=1)
        recent_iso = now.isoformat().replace("+00:00", "Z")
        old_iso = (now - timedelta(hours=2)).isoformat().replace("+00:00", "Z")
        assert _within_lookback(recent_iso, cutoff)
        assert not _within_lookback(old_iso, cutoff)

    def test_within_lookback_strips_subnano_precision(self):
        from datetime import datetime, timedelta

        from media_preview_generator.processing._embyish import _within_lookback

        cutoff = datetime.now(UTC) - timedelta(hours=1)
        # Jellyfin / Emby emit .NET-style 7-digit fractional seconds.
        candidate = (datetime.now(UTC)).strftime("%Y-%m-%dT%H:%M:%S.1234567+00:00")
        assert _within_lookback(candidate, cutoff)

    def test_within_lookback_rejects_garbage(self):
        from datetime import datetime, timedelta

        from media_preview_generator.processing._embyish import _within_lookback

        cutoff = datetime.now(UTC) - timedelta(hours=1)
        assert not _within_lookback("not a date", cutoff)
        assert not _within_lookback("", cutoff)

    def test_format_title_episode_and_movie(self):
        from media_preview_generator.processing._embyish import _format_title

        episode = {
            "Name": "Pilot",
            "SeriesName": "Show",
            "ParentIndexNumber": 1,
            "IndexNumber": 1,
        }
        movie = {"Name": "Cool Movie"}
        assert _format_title(episode) == "Show - S01E01 - Pilot"
        assert _format_title(movie) == "Cool Movie"

    def test_scan_recently_added_filters_window_and_path_maps(self):
        from datetime import datetime, timedelta

        proc = EmbyProcessor()
        cfg = _config(
            "srv-x",
            ServerType.EMBY,
            mappings=[{"remote_prefix": "/r", "local_prefix": "/l"}],
        )
        now = datetime.now(UTC)
        recent_iso = now.isoformat().replace("+00:00", "Z")
        old_iso = (now - timedelta(hours=72)).isoformat().replace("+00:00", "Z")

        with patch("media_preview_generator.processing.emby.EmbyServer") as klass:
            instance = MagicMock()
            klass.return_value = instance
            instance.query_items.return_value = [
                {"Id": "i1", "Name": "Recent", "Path": "/r/recent.mkv", "DateCreated": recent_iso},
                {"Id": "i2", "Name": "Old", "Path": "/r/old.mkv", "DateCreated": old_iso},
            ]
            # Single-version pass-through: real media_item_versions returns
            # the top-level (Id, Path) for MediaSourceCount<=1 with no extra call.
            instance.media_item_versions.side_effect = lambda raw: [
                (str(raw.get("Id") or ""), str(raw.get("Path") or ""))
            ]

            items = list(proc.scan_recently_added(cfg, lookback_hours=24))

        assert len(items) == 1
        assert items[0].canonical_path == "/l/recent.mkv"
        assert items[0].title == "Recent"
        assert items[0].item_id_by_server == {"srv-x": "i1"}
        assert instance.query_items.call_args.args[0]["CollapseBoxSetItems"] == "false"

    def test_scan_recently_added_fans_out_multi_version(self):
        """A recently-added multi-version item must yield one ProcessableItem
        per version, each keyed by its own MediaSource id and path-mapped
        independently — the recently-added analog of the list_items #268 fix."""
        from datetime import datetime

        proc = EmbyProcessor()
        cfg = _config(
            "srv-x",
            ServerType.EMBY,
            mappings=[{"remote_prefix": "/r", "local_prefix": "/l"}],
        )
        recent_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")

        with patch("media_preview_generator.processing.emby.EmbyServer") as klass:
            instance = MagicMock()
            klass.return_value = instance
            instance.query_items.return_value = [
                {
                    "Id": "item1",
                    "Name": "Multi",
                    "Path": "/r/Multi - 2160p.mkv",
                    "DateCreated": recent_iso,
                    "MediaSourceCount": 2,
                },
            ]
            instance.media_item_versions.return_value = [
                ("item1", "/r/Multi - 2160p.mkv"),
                ("alt", "/r/Multi - 1080p.mkv"),
            ]

            items = list(proc.scan_recently_added(cfg, lookback_hours=24))

        assert len(items) == 2
        by_path = {i.canonical_path: i.item_id_by_server["srv-x"] for i in items}
        assert by_path == {"/l/Multi - 2160p.mkv": "item1", "/l/Multi - 1080p.mkv": "alt"}

    def test_scan_recently_added_carries_a_movies_original_title(self):
        from datetime import datetime

        proc = EmbyProcessor()
        cfg = _config("srv-x", ServerType.EMBY)
        recent_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        rows = [
            ("1", "Movie", "Ms. President", "PREZIDENTKA"),
            ("2", "Movie", "Same", "same"),
            ("3", "Episode", "Pilot", "Pilote"),
        ]

        with patch("media_preview_generator.processing.emby.EmbyServer") as klass:
            instance = MagicMock()
            klass.return_value = instance
            instance.query_items.return_value = [
                {"Id": i, "Type": kind, "Name": name, "OriginalTitle": original, "Path": f"/r/{i}.mkv",
                 "DateCreated": recent_iso}
                for i, kind, name, original in rows
            ]  # fmt: skip
            instance.media_item_versions.side_effect = lambda raw: [(raw["Id"], raw["Path"])]

            items = list(proc.scan_recently_added(cfg, lookback_hours=24))

        assert [i.original_title for i in items] == ["PREZIDENTKA", None, None]
        assert "OriginalTitle" in instance.query_items.call_args.args[0]["Fields"]


class TestPlexProcessorRecentlyAdded:
    """Plex recently-added scan must store the bare ratingKey, not item.key.

    Regression test: PlexAPI's ``m.key`` is the URL ``/library/metadata/<id>``;
    storing that as the item_id doubles the prefix when PlexBundleAdapter
    builds ``/library/metadata/{item_id}/tree``, which silently 404s and
    marks every recently-added item SKIPPED_NOT_INDEXED. The full-library
    scan path is already protected by ``_plex_item_id`` in servers/plex.py;
    this test asserts the recently-added scan path does the same.
    """

    def test_item_id_is_bare_ratingkey_not_url(self):
        from datetime import datetime

        proc = PlexProcessor()
        cfg = _config(
            "srv-plex",
            ServerType.PLEX,
            mappings=[{"remote_prefix": "/r", "local_prefix": "/l"}],
        )

        section = MagicMock()
        section.key = "1"
        section.title = "Movies"
        section.METADATA_TYPE = "movie"

        item = MagicMock()
        item.key = "/library/metadata/54321"
        item.ratingKey = 54321
        item.title = "Recent Movie"
        # plexapi always produces naive local-time values via
        # datetime.fromtimestamp(unix_ts) (no tz arg). Use the same path
        # so the test data matches what the production code receives —
        # otherwise to_utc_naive (which assumes naive == local) skews
        # the comparison by the host's UTC offset on non-UTC test
        # runners (CI box AEST is UTC+10 → 10h drift → silent drop).
        import time as _time

        item.addedAt = datetime.fromtimestamp(_time.time())
        item.locations = ["/r/recent.mkv"]

        with patch("media_preview_generator.processing.plex.PlexServer") as klass:
            instance = MagicMock()
            klass.return_value = instance
            plex_obj = MagicMock()
            plex_obj.library.sections.return_value = [section]
            instance._connect.return_value = plex_obj
            section.search.return_value = [item]

            results = list(proc.scan_recently_added(cfg, lookback_hours=1))

        assert len(results) == 1
        # Must be the bare ratingKey "54321", NOT the URL "/library/metadata/54321".
        # Storing the URL form would double-prefix the /tree query and silently
        # 404 every item.
        assert results[0].item_id_by_server == {"srv-plex": "54321"}
        assert results[0].canonical_path == "/l/recent.mkv"
        assert results[0].title == "Recent Movie"

    def test_scan_recently_added_fans_out_multi_version(self):
        """One Plex item with a 4K and a 1080p file (or a film in parts) needs a preview for every file."""
        import time

        cfg = _config("srv-plex", ServerType.PLEX, mappings=[{"remote_prefix": "/r", "local_prefix": "/l"}])
        section = MagicMock()
        section.key = "1"
        section.METADATA_TYPE = "movie"
        item = MagicMock()
        item.ratingKey = 7
        item.title = "Multi"
        item.originalTitle = "Mehrfach"
        item.addedAt = datetime.fromtimestamp(time.time())
        item.locations = ["/r/Multi - 2160p.mkv", "/r/Multi - 1080p.mkv"]
        section.search.return_value = [item]

        with patch("media_preview_generator.processing.plex.PlexServer") as klass:
            klass.return_value._connect.return_value.library.sections.return_value = [section]
            items = list(PlexProcessor().scan_recently_added(cfg, lookback_hours=1))

        assert [i.canonical_path for i in items] == ["/l/Multi - 2160p.mkv", "/l/Multi - 1080p.mkv"]
        assert [(i.title, i.library_id, i.item_id_by_server) for i in items] == [("Multi", "1", {"srv-plex": "7"})] * 2

    @pytest.mark.parametrize(("attrs", "expected"), [(' originalTitle="PREZIDENTKA"', "PREZIDENTKA"), ("", None)])
    def test_a_movies_original_title_is_carried_without_reloading_it(self, attrs, expected):
        import time
        from xml.etree import ElementTree

        from plexapi.video import Movie

        plex_server = MagicMock()
        movie = Movie(
            plex_server,
            ElementTree.fromstring(
                f'<Video ratingKey="54321" key="/library/metadata/54321" type="movie" title="Ms. President" '
                f'year="2024" addedAt="{int(time.time())}"{attrs}>'
                '<Media><Part file="/r/recent.mkv" hash="abc"/></Media></Video>'
            ),
            initpath="/library/sections/1/all",
        )
        section = MagicMock()
        section.key = "1"
        section.METADATA_TYPE = "movie"
        section.search.return_value = [movie]

        with patch("media_preview_generator.processing.plex.PlexServer") as klass:
            plex_obj = MagicMock()
            plex_obj.library.sections.return_value = [section]
            klass.return_value._connect.return_value = plex_obj
            (item,) = PlexProcessor().scan_recently_added(_config("srv-plex", ServerType.PLEX), lookback_hours=1)

        assert item.original_title == expected
        plex_server.query.assert_not_called()


class TestPlexRecentlyAddedPhotoLibraries:
    _CONFIG = replace(
        _config("srv-plex", ServerType.PLEX),
        libraries=[
            Library(id="5", name="Phone", remote_paths=("/r/phone",), enabled=True, kind="photo"),
            Library(id="2", name="Movies", remote_paths=("/r/movies",), enabled=True, kind="movie"),
        ],
    )

    @staticmethod
    def _section(key: str, metadata_type: str) -> MagicMock:
        section = MagicMock()
        section.key = key
        section.title = f"Library {key}"
        section.METADATA_TYPE = metadata_type
        return section

    def test_clips_are_asked_for_with_the_cutoff_and_keep_their_own_title(self):
        import time

        photos = self._section("5", "photo")
        clip = MagicMock()
        clip.ratingKey = 7
        clip.title = "IMG_0001"
        clip.addedAt = datetime.fromtimestamp(time.time())
        clip.locations = ["/r/phone/IMG_0001.mp4"]

        with patch("media_preview_generator.processing.plex.PlexServer") as klass:
            plex_obj = klass.return_value._connect.return_value
            plex_obj.library.sections.return_value = [photos]
            plex_obj.fetchItems.return_value = [clip]
            before = int(time.time()) - 3600
            (item,) = PlexProcessor().scan_recently_added(self._CONFIG, lookback_hours=1)
            after = int(time.time()) - 3600

        (ekey,) = plex_obj.fetchItems.call_args.args
        since = int(ekey.split("addedAt>>=")[1].split("&")[0])
        assert before <= since <= after
        assert ekey == f"/library/sections/5/all?type=12&addedAt>>={since}&sort=addedAt:desc,id:asc"
        photos.search.assert_not_called()
        assert (item.title, item.library_id, item.item_id_by_server) == ("IMG_0001", "5", {"srv-plex": "7"})
        assert item.canonical_path == "/r/phone/IMG_0001.mp4"
        assert item.original_title is None

    def test_a_failing_listing_warns_and_the_next_library_still_runs(self, monkeypatch):
        from loguru import logger

        movies = self._section("2", "movie")
        movies.search.return_value = []
        warnings: list[str] = []
        sink = logger.add(lambda m: warnings.append(str(m)), level="WARNING")
        monkeypatch.setattr("media_preview_generator.plex_client.time.sleep", lambda *_: None)
        try:
            with patch("media_preview_generator.processing.plex.PlexServer") as klass:
                plex_obj = klass.return_value._connect.return_value
                plex_obj.library.sections.return_value = [self._section("5", "photo"), movies]
                plex_obj.fetchItems.side_effect = RuntimeError("boom")
                with pytest.raises(LibrariesNotListedError, match="Library 5.*boom"):
                    list(PlexProcessor().scan_recently_added(self._CONFIG, lookback_hours=1))
        finally:
            logger.remove(sink)

        assert any("Library 5" in w and "boom" in w for w in warnings)
        movies.search.assert_called_once()

    @pytest.mark.parametrize("failing", ["connect", "sections"])
    def test_a_plex_that_cannot_be_asked_is_raised_not_listed_as_empty(self, failing, monkeypatch):
        monkeypatch.setattr("media_preview_generator.plex_client.time.sleep", lambda *_: None)
        with patch("media_preview_generator.processing.plex.PlexServer") as klass:
            plex_obj = klass.return_value._connect.return_value
            if failing == "connect":
                klass.return_value._connect.side_effect = ConnectionError("refused")
            else:
                plex_obj.library.sections.side_effect = ConnectionError("refused")
            with pytest.raises(ConnectionError, match="refused"):
                list(PlexProcessor().scan_recently_added(self._CONFIG, lookback_hours=1))

    @pytest.mark.parametrize(
        "saved",
        [[], [Library(id=i, name=i, remote_paths=(), enabled=True) for i in ("5", "2")]],
        ids=["no-saved-list", "saved-without-kinds"],
    )
    def test_photo_libraries_nobody_switched_on_are_left_out(self, saved):
        """They start off. A saved list without kinds can't tell that someone switched one on."""
        movies = self._section("2", "movie")
        movies.search.return_value = []
        config = replace(_config("srv-plex", ServerType.PLEX), libraries=saved)
        with patch("media_preview_generator.processing.plex.PlexServer") as klass:
            plex_obj = klass.return_value._connect.return_value
            plex_obj.library.sections.return_value = [self._section("5", "photo"), movies]
            assert list(PlexProcessor().scan_recently_added(config, lookback_hours=1)) == []

        plex_obj.fetchItems.assert_not_called()
        movies.search.assert_called_once()


class TestRecentlyAddedSkipsPreviewsOffLibraries:
    """A recently-added preview scan walks only libraries with Previews on, as a full scan does."""

    _LIBS = (
        Library(id="1", name="TV", remote_paths=("/r/tv",), enabled=False),
        Library(id="2", name="Movies", remote_paths=("/r/movies",), enabled=True),
    )

    @pytest.mark.parametrize(
        ("libraries", "library_ids", "walked"),
        [
            (_LIBS, None, ["2"]),
            (_LIBS, ["1", "2"], ["2"]),
            (_LIBS, ["1"], []),
            ((), None, ["1", "2"]),  # no saved library list: every library, as a full scan does
        ],
        ids=["all", "asked-for-both", "asked-for-off-only", "no-saved-list"],
    )
    def test_plex_walks_only_previews_on_sections(self, libraries, library_ids, walked):
        from dataclasses import replace

        cfg = replace(_config("srv-plex", ServerType.PLEX), libraries=libraries)
        sections = []
        for key in ("1", "2"):
            section = MagicMock()
            section.key = key
            section.METADATA_TYPE = "movie"
            section.search.return_value = []
            sections.append(section)

        with patch("media_preview_generator.processing.plex.PlexServer") as klass:
            klass.return_value._connect.return_value.library.sections.return_value = sections
            list(PlexProcessor().scan_recently_added(cfg, lookback_hours=1, library_ids=library_ids))

        assert [s.key for s in sections if s.search.called] == walked

    _LIBS_BOTH_ON = (
        Library(id="1", name="TV", remote_paths=("/r/tv",), enabled=True),
        Library(id="2", name="Movies", remote_paths=("/r/movies",), enabled=True),
    )

    @pytest.mark.parametrize(
        ("processor", "client_path"),
        [
            (EmbyProcessor, "media_preview_generator.processing.emby.EmbyServer"),
            (JellyfinProcessor, "media_preview_generator.processing.jellyfin.JellyfinServer"),
        ],
        ids=["emby", "jellyfin"],
    )
    @pytest.mark.parametrize(
        ("libraries", "library_ids", "parent_ids"),
        [
            (_LIBS, None, ["2"]),
            (_LIBS, ["1", "2"], ["2"]),
            # #432: Emby 500s ("Unrecognized Guid format") and Jellyfin 400s on a comma-joined ParentId,
            # so two Previews-on libraries must be two queries.
            (_LIBS_BOTH_ON, None, ["1", "2"]),
            ((), None, [None]),  # no saved library list: every library, as a full scan does
        ],
        ids=["all", "asked-for-both", "two-previews-on", "no-saved-list"],
    )
    def test_embyish_queries_each_previews_on_library_separately(
        self, processor, client_path, libraries, library_ids, parent_ids
    ):
        from dataclasses import replace

        server_type = ServerType.EMBY if processor is EmbyProcessor else ServerType.JELLYFIN
        cfg = replace(_config("srv-x", server_type), libraries=libraries)
        with patch(client_path) as klass:
            klass.return_value.query_items.return_value = []
            list(processor().scan_recently_added(cfg, lookback_hours=24, library_ids=library_ids))

        queried = [c.args[0].get("ParentId") for c in klass.return_value.query_items.call_args_list]
        assert queried == parent_ids

    def test_embyish_yields_recent_items_from_every_library(self):
        from dataclasses import replace
        from datetime import datetime

        cfg = replace(_config("srv-x", ServerType.EMBY), libraries=self._LIBS_BOTH_ON)
        now = datetime.now(UTC).isoformat()
        rows = {
            "1": [{"Id": "ep", "Name": "Ep", "Path": "/r/tv/ep.mkv", "DateCreated": now}],
            "2": [{"Id": "film", "Name": "Film", "Path": "/r/movies/film.mkv", "DateCreated": now}],
        }
        with patch("media_preview_generator.processing.emby.EmbyServer") as klass:
            client = klass.return_value
            client.query_items.side_effect = lambda params: rows[params["ParentId"]]
            client.media_item_versions.side_effect = lambda raw: [(raw["Id"], raw["Path"])]
            items = list(EmbyProcessor().scan_recently_added(cfg, lookback_hours=24))

        assert sorted(i.item_id_by_server["srv-x"] for i in items) == ["ep", "film"]

    def test_emby_asked_only_for_a_previews_off_library_queries_nothing(self):
        from dataclasses import replace

        cfg = replace(_config("srv-x", ServerType.EMBY), libraries=self._LIBS)
        with patch("media_preview_generator.processing.emby.EmbyServer") as klass:
            items = list(EmbyProcessor().scan_recently_added(cfg, lookback_hours=24, library_ids=["1"]))

        assert items == []
        klass.return_value.query_items.assert_not_called()
