"""The cassette scrubbers that keep real ids, titles and paths out of recorded server answers."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from vcr.request import Request

from tests.helpers.vcr_scrub import _scrub_request_uri, _scrub_response_body

pytestmark = pytest.mark.tooling

SYNTH_E01 = "/media/synth-chapters/Synth Chapters (2021)/Season 01/Synth Chapters (2021) - S01E01.webm"
SYNTH_E01_EXTENDED = (
    "/media/synth-chapters/Synth Chapters (2021)/Season 01/Synth Chapters (2021) - S01E01 - Extended.webm"
)


class TestUserIdScrub:
    """The recording user's id is recorded as FAKE_USER_ID; any other id is left as sent, so it can't match on
    replay."""

    USER_ID = "0123456789abcdef0123456789abcdef"

    @staticmethod
    def _scrubbed(uri):
        return _scrub_request_uri(Request("GET", uri, None, {})).uri

    @pytest.mark.parametrize("variable", ["EMBY_USER_ID", "JELLYFIN_USER_ID", "EMBY49_USER_ID"])
    @pytest.mark.parametrize(
        ("sent", "recorded"),
        [
            (f"/Users/{USER_ID}/Items/51?Fields=Chapters", "/Users/FAKE_USER_ID/Items/51?Fields=Chapters"),
            (f"/Users/{USER_ID}", "/Users/FAKE_USER_ID"),
            (f"/Items?Limit=1&UserId={USER_ID}&Fields=Path", "/Items?Limit=1&UserId=FAKE_USER_ID&Fields=Path"),
        ],
        ids=["path", "path-end", "query"],
    )
    def test_the_recording_users_id_becomes_fake(self, monkeypatch, variable, sent, recorded):
        monkeypatch.setenv(variable, self.USER_ID)
        assert self._scrubbed(f"http://127.0.0.1:18096{sent}") == f"http://fake-server{recorded}"

    def test_another_id_is_left_as_sent(self, monkeypatch):
        monkeypatch.setenv("EMBY_USER_ID", self.USER_ID)
        assert (
            self._scrubbed("http://127.0.0.1:18096/Users/fedcba9876543210fedcba9876543210/Items/51")
            == "http://fake-server/Users/fedcba9876543210fedcba9876543210/Items/51"
        )


class TestServerIdentityScrub:
    """What names the recording server, or says where it is, never reaches a cassette."""

    @staticmethod
    def _scrubbed(path, body):
        _scrub_request_uri(Request("GET", f"http://127.0.0.1:18096{path}", None, {}))
        return _scrub_response_body({"headers": {}, "body": {"string": body}})["body"]["string"]

    @pytest.mark.parametrize("path", ["/System/Info", "/System/Info/Public"])
    def test_the_server_id_of_system_info_becomes_fake_and_public_app_ids_stay(self, path):
        body = json.dumps({"Version": "10.11", "Id": "88914c1f", "CastReceiverApplications": [{"Id": "F007D354"}]})
        assert json.loads(self._scrubbed(path, body)) == {
            "Version": "10.11",
            "Id": "FAKE_SERVER_ID",
            "CastReceiverApplications": [{"Id": "F007D354"}],
        }

    def test_the_id_in_any_other_answer_stays(self):
        assert json.loads(self._scrubbed("/MediaPreviewBridge/Markers/51", '{"Id": "51"}')) == {"Id": "51"}

    @pytest.mark.parametrize(
        ("body", "secret", "replacement"),
        [
            ('<MediaContainer size="0" countryCode="aus" />', "aus", 'countryCode="FAKE_COUNTRY"'),
            ('{"MediaContainer": {"countryCode": "aus"}}', "aus", '"countryCode":"FAKE_COUNTRY"'),
            (
                '<MediaContainer size="1" librarySectionUUID="448f0d70-308d" />',
                "448f0d70",
                'librarySectionUUID="FAKE_LIBRARY_UUID"',
            ),
            (
                '{"MediaContainer": {"librarySectionUUID": "448f0d70-308d"}}',
                "448f0d70",
                '"librarySectionUUID":"FAKE_LIBRARY_UUID"',
            ),
            ('<MediaContainer machineIdentifier="9f3ab21c" />', "9f3ab21c", 'machineIdentifier="FAKE_PLEX_MID"'),
            (
                '{"MediaContainer": {"machineIdentifier": "9f3ab21c"}}',
                "9f3ab21c",
                '"machineIdentifier":"FAKE_PLEX_MID"',
            ),
            ('<MediaContainer friendlyName="Attic NAS" />', "Attic NAS", 'friendlyName="FAKE_PLEX_NAME"'),
            ('{"MediaContainer": {"friendlyName": "Attic NAS"}}', "Attic NAS", '"friendlyName":"FAKE_PLEX_NAME"'),
            (
                '<MediaContainer myPlexUsername="who@example.org" />',
                "who@example.org",
                'myPlexUsername="plex-user@example.invalid"',
            ),
            (
                '{"MediaContainer": {"myPlexUsername": "who@example.org"}}',
                "who@example.org",
                '"myPlexUsername":"plex-user@example.invalid"',
            ),
            ('{"ServerId": "9f3ab21c"}', "9f3ab21c", '"ServerId":"FAKE_SERVER_ID"'),
            ('{"ServerName": "Attic NAS"}', "Attic NAS", '"ServerName":"FAKE_SERVER_NAME"'),
            ('{"WanAddress": "http://203.0.113.7:8096"}', "203.0.113.7", '"WanAddress":"http://FAKE_WAN_IP:0"'),
            (
                '{"RemoteAddresses": ["http://203.0.113.7:8096"]}',
                "203.0.113.7",
                '"RemoteAddresses":["http://FAKE_WAN_IP:0"]',
            ),
            ('{"LocalAddress": "http://10.9.8.7:8096"}', "10.9.8.7", '"LocalAddress":"http://FAKE_LAN_IP:0"'),
            ('{"LocalAddresses": ["http://10.9.8.7:8096"]}', "10.9.8.7", '"LocalAddresses":["http://FAKE_LAN_IP:0"]'),
            ('{"MacAddress": "02:42:AC:11:00:02"}', "02:42:AC:11:00:02", '"MacAddress":"FAKE_MAC_ADDRESS"'),
        ],
        ids=[
            "country-xml",
            "country-json",
            "library-uuid-xml",
            "library-uuid-json",
            "machine-id-xml",
            "machine-id-json",
            "friendly-name-xml",
            "friendly-name-json",
            "account-email-xml",
            "account-email-json",
            "server-id",
            "server-name",
            "wan-address",
            "remote-addresses",
            "lan-address",
            "local-addresses",
            "mac-address",
        ],
    )
    def test_an_identifying_value_becomes_fake(self, body, secret, replacement):
        scrubbed = self._scrubbed("/", body)
        assert secret not in scrubbed
        assert replacement in scrubbed

    @pytest.mark.parametrize("name", ["Set-Cookie", "set-cookie"])
    def test_a_cookie_the_server_sets_becomes_fake(self, name):
        # vcrpy's filter_headers covers request headers only.
        answer = {"headers": {name: ["session=abc123"], "Server": ["Kestrel"]}, "body": {"string": ""}}
        assert _scrub_response_body(answer)["headers"] == {name: ["FAKE_SET_COOKIE"], "Server": ["Kestrel"]}

    @pytest.mark.parametrize(
        ("name", "recorded"),
        [("Private-Network-Access-Id", "FAKE_PNA_ID"), ("Private-Network-Access-Name", "FAKE_PNA_NAME")],
    )
    def test_a_header_naming_the_server_becomes_fake(self, name, recorded):
        answer = {"headers": {name: ["9f3ab21c"]}, "body": {"string": ""}}
        assert _scrub_response_body(answer)["headers"] == {name: [recorded]}


class TestItemsWithoutPathScrub:
    """An ``Items`` answer asked for other fields than ``Path`` is kept only when every version's file is synthetic."""

    @staticmethod
    def _kept_items(sources):
        # _scrub_response_body reads the request path and query off module-level state that _scrub_request_uri
        # sets (vcrpy calls the two hooks back to back), so pin that state here instead of inheriting another test's.
        _scrub_request_uri(Request("GET", "http://fake-server/Items?Ids=53&Fields=Path,MediaSources", None, {}))
        body = json.dumps({"Items": [{"Id": "53", "MediaSources": sources}], "TotalRecordCount": 1})
        scrubbed = _scrub_response_body({"headers": {}, "body": {"string": body}})
        return json.loads(scrubbed["body"]["string"])["Items"]

    def test_synthetic_versions_are_kept(self):
        sources = [{"ItemId": "55", "Path": SYNTH_E01_EXTENDED}, {"ItemId": "53", "Path": SYNTH_E01}]
        assert self._kept_items(sources) == [{"Id": "53", "MediaSources": sources}]

    @pytest.mark.parametrize(
        "sources",
        [[{"ItemId": "53", "Path": SYNTH_E01}, {"ItemId": "9", "Path": "/data/tv/Real Show - S01E01.mkv"}], [], None],
        ids=["one-real-file", "no-sources", "no-sources-field"],
    )
    def test_anything_else_is_dropped(self, sources):
        assert self._kept_items(sources) == []


class TestIdLookupScrub:
    """The recording scrub keeps an ``/Items?Ids=`` answer's items as ``Id`` and ``Type`` only (no path to vouch
    for)."""

    ITEM = {"Id": "3d92", "Type": "Episode", "Name": "Real Show", "SeriesName": "Real Show", "ImageTags": {"P": "1"}}

    @staticmethod
    def _items(uri):
        _scrub_request_uri(SimpleNamespace(uri=uri))
        body = json.dumps({"Items": [dict(TestIdLookupScrub.ITEM)], "TotalRecordCount": 1})
        return json.loads(_scrub_response_body({"headers": {}, "body": {"string": body}})["body"]["string"])["Items"]

    def test_an_id_lookup_keeps_only_id_and_type(self):
        assert self._items("http://jf:8096/Items?Ids=3d92") == [{"Id": "3d92", "Type": "Episode"}]

    @pytest.mark.parametrize(
        "uri",
        [
            "http://jf:8096/Items?Ids=3d92&Fields=Path",
            "http://jf:8096/Items?ParentId=1",
            "http://jf:8096/Users/u/Items",
        ],
        ids=["more-params", "not-an-id-lookup", "other-path"],
    )
    def test_any_other_items_answer_is_dropped(self, uri):
        assert self._items(uri) == []


STACK_FILE = "/media/Movies/Test Movie H264 (2024)/Test Movie H264 (2024).mkv"


def _scrub(path, body):
    _scrub_request_uri(SimpleNamespace(uri=f"http://fake-server{path}"))
    return _scrub_response_body({"headers": {}, "body": {"string": body}})["body"]["string"]


def _plex_xml(children, attributes=""):
    return f'<?xml version="1.0" encoding="UTF-8"?>\n<MediaContainer size="1"{attributes}>{children}</MediaContainer>'


class TestPlexXmlScrub:
    """A child of a Plex ``MediaContainer`` is recorded only when every path in it is the test stack's."""

    @pytest.mark.parametrize(
        "child",
        [
            f'<Video title="Test Movie"><Media><Part file="{STACK_FILE}" /></Media></Video>',
            '<Video title="Show"><Part file="/media/TV Shows/Test Show/Season 01/Test Show - S01E01.mkv" /></Video>',
            f'<Video title="Synth"><Part file="{SYNTH_E01}" /></Video>',
            '<Directory title="Movies" key="1"><Location path="/media/Movies" /></Directory>',
            f'<MetadataItem title="Test Movie"><MediaItem><MediaPart file="{STACK_FILE}" /></MediaItem></MetadataItem>',
        ],
        ids=["movie", "tv-shows", "synth", "library", "tree"],
    )
    def test_the_test_stacks_items_are_recorded(self, child):
        body = _plex_xml(child, ' librarySectionTitle="Movies" title1="Movies"')
        assert _scrub("/library/sections/1/all", body) == body

    @pytest.mark.parametrize(
        "child",
        [
            '<Video title="Private"><Part file="/media/Movies/Private (2020)/Private.mkv" /></Video>',
            '<Video ratingKey="5" key="/library/metadata/5" title="Private" />',
            '<Directory key="/library/metadata/1/children" title="Private" />',
            '<Directory key="1" title="Private"><Location path="/media/Movies" /><Location path="/mnt/a" /></Directory>',
            '<Directory key="2" title="Private"><Location path="/mnt/secret" /></Directory>',
            '<MetadataItem title="Private"><MediaItem><MediaPart file="/mnt/Private.mkv" /></MediaItem></MetadataItem>',
            '<Track key="/library/metadata/9" title="Private"><Media><Part file="/srv/Private.flac" /></Media></Track>',
            '<Photo title="Private"><Media><Part file="/srv/Private.jpg" /></Media></Photo>',
        ],
        ids=["common-mount", "no-path", "slash-key", "one-of-two", "other-library", "tree", "track", "photo"],
    )
    def test_anything_else_becomes_a_stub_and_the_library_name_goes(self, child):
        body = _plex_xml(child, ' librarySectionTitle="Private Lib" title1="Private Lib" title2="Private Lib"')
        scrubbed = _scrub("/library/sections/1/all", body)
        assert "Private" not in scrubbed
        assert "/srv/" not in scrubbed and "/mnt/" not in scrubbed
        assert scrubbed.count('title="FAKE"') == 1

    def test_an_item_is_judged_on_its_own(self):
        kept = f'<Video title="Test Movie"><Part file="{STACK_FILE}" /></Video>'
        scrubbed = _scrub("/", _plex_xml(kept + '<Video title="Private"><Part file="/mnt/p.mkv" /></Video>'))
        assert kept in scrubbed
        assert "Private" not in scrubbed

    def test_an_empty_listing_keeps_no_library_name(self):
        assert "Private" not in _scrub("/", _plex_xml("", ' librarySectionTitle="Private Lib"'))

    def test_scrubbing_twice_changes_nothing_more(self):
        once = _scrub("/", _plex_xml('<Video title="Private" />', ' title1="Private"'))
        assert _scrub("/", once) == once


class TestJsonItemScrub:
    """The same rule for JSON: listings, top-level lists, Plex containers and single answers."""

    PRIVATE = {"Name": "Private", "Path": "/mnt/Private.mkv"}
    STACK = {"Name": "Test Movie", "Path": STACK_FILE}

    def test_a_listing_keeps_the_test_stacks_items_and_counts_them(self):
        body = json.dumps({"Items": [self.STACK, self.PRIVATE], "TotalRecordCount": 2})
        assert json.loads(_scrub("/Items", body)) == {"Items": [self.STACK], "TotalRecordCount": 1}

    def test_a_top_level_list_is_filtered_item_by_item(self):
        libraries = [
            {"Name": "Movies", "Locations": ["/jf-media/Movies"]},
            {"Name": "Private", "Locations": ["/jf-media/Movies", "/mnt/films"]},
        ]
        assert json.loads(_scrub("/Library/VirtualFolders", json.dumps(libraries))) == libraries[:1]

    def test_a_plex_container_drops_the_item_and_the_library_name(self):
        container = {"size": 2, "librarySectionTitle": "Private Lib", "Metadata": []}
        container["Metadata"] = [{"title": "Private", "Media": [{"Part": [{"file": "/mnt/Private.mkv"}]}]}]
        scrubbed = json.loads(_scrub("/library", json.dumps({"MediaContainer": container})))["MediaContainer"]
        assert scrubbed == {"size": 0, "librarySectionTitle": "FAKE", "Metadata": []}

    def test_a_single_item_outside_the_test_stack_is_replaced(self):
        assert json.loads(_scrub("/Users/u/Items/5", json.dumps(self.PRIVATE))) == {"Name": "FAKE"}

    @pytest.mark.parametrize("key", ["Name", "name", "Title", "title"])
    def test_an_answer_with_no_path_loses_only_its_name(self, key):
        body = json.dumps({"itemId": "7", key: "Private", "type": "Movie"})
        assert json.loads(_scrub("/MediaPreviewBridge/ResolvePath", body)) == {
            "itemId": "7",
            key: "FAKE",
            "type": "Movie",
        }
