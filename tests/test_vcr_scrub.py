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
    """The recording user's id is recorded as FAKE_USER_ID; any other id is left as sent, so it can't match on replay."""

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
        ],
        ids=["country-xml", "country-json", "library-uuid-xml", "library-uuid-json"],
    )
    def test_plex_country_and_library_uuid_become_fake(self, body, secret, replacement):
        scrubbed = self._scrubbed("/", body)
        assert secret not in scrubbed
        assert replacement in scrubbed

    @pytest.mark.parametrize("name", ["Set-Cookie", "set-cookie"])
    def test_a_cookie_the_server_sets_becomes_fake(self, name):
        # vcrpy's filter_headers covers request headers only.
        answer = {"headers": {name: ["session=abc123"], "Server": ["Kestrel"]}, "body": {"string": ""}}
        assert _scrub_response_body(answer)["headers"] == {name: ["FAKE_SET_COOKIE"], "Server": ["Kestrel"]}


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
    """The recording scrub keeps an ``/Items?Ids=`` answer's items as ``Id`` and ``Type`` only (no path to vouch for)."""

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
