"""Tests for the universal webhook router (auto-detection + dispatch)."""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from media_preview_generator.web import webhook_batching, webhook_history
from media_preview_generator.web.jobs import get_job_manager
from media_preview_generator.web.settings_manager import get_settings_manager

pytest_plugins = ["tests.helpers.webhook_fixtures"]
pytestmark = pytest.mark.usefixtures("no_early_scan")

SHARED_FLASK_APP = True


@pytest.fixture
def webhook_token():
    """Configure a known webhook secret and return it.

    The existing webhooks_bp authenticator reads ``webhook_secret``
    (not ``webhook_token``) from settings — match that key name.
    """
    sm = get_settings_manager()
    sm.set("webhook_secret", "test-token")
    return "test-token"


@pytest.fixture
def auth_headers(webhook_token):
    return {"X-Auth-Token": webhook_token}


def _seed_servers(servers: list[dict]) -> None:
    sm = get_settings_manager()
    sm.set("media_servers", servers)


def _server(server_id, vendor, remote_path=None, **extra):
    """A media_servers entry, with one library rooted at ``remote_path`` when given; ``extra`` overrides any key."""
    return {
        "id": server_id,
        "type": vendor,
        "name": server_id,
        "enabled": True,
        "url": f"http://{server_id}:8096",
        "auth": {"token": "tok"} if vendor == "plex" else {"method": "api_key", "api_key": "k"},
        "libraries": [{"id": "1", "name": "Library", "remote_paths": [remote_path], "enabled": True}]
        if remote_path
        else [],
        **extra,
    }


class TestSonarrWebhook:
    def test_path_payload_dispatched(self, client, auth_headers):
        _seed_servers([_server("emby-1", "emby", "/data/tv")])

        with patch(
            "media_preview_generator.web.webhooks.create_vendor_webhook_job",
            return_value="job-fake-12345678",
        ) as proc:
            response = client.post(
                "/api/webhooks/incoming",
                headers={**auth_headers, "Content-Type": "application/json"},
                data=json.dumps(
                    {
                        "eventType": "Download",
                        "series": {"path": "/data/tv/Foo"},
                        "episodeFile": {"path": "/data/tv/Foo/S01E01.mkv"},
                    }
                ),
            )

        assert response.status_code == 202
        body = response.get_json()
        assert body["status"] == "queued"
        assert body["kind"] == "sonarr"
        proc.assert_called_once()
        assert proc.call_args.kwargs["canonical_path"] == "/data/tv/Foo/S01E01.mkv"
        assert proc.call_args.kwargs["source"] == "sonarr", (
            "source label flows into the Job UI source chip — silent re-tagging would mislead operators"
        )


class TestRadarrWebhook:
    def test_radarr_payload_classified_correctly(self, client, auth_headers):
        with patch(
            "media_preview_generator.web.webhooks.create_vendor_webhook_job",
            return_value="job-fake-12345678",
        ) as proc:
            response = client.post(
                "/api/webhooks/incoming",
                headers={**auth_headers, "Content-Type": "application/json"},
                data=json.dumps(
                    {
                        "eventType": "Download",
                        "movie": {"folderPath": "/data/movies/Bar"},
                        "movieFile": {"path": "/data/movies/Bar/Bar.mkv"},
                    }
                ),
            )

        assert response.status_code == 202
        assert response.get_json()["kind"] == "radarr"
        proc.assert_called_once()
        # The file is movieFile.path, not the movie's folder.
        assert proc.call_args.kwargs["canonical_path"] == "/data/movies/Bar/Bar.mkv"
        assert proc.call_args.kwargs["source"] == "radarr"


def _case(vendor, servers, remote_path, payload, canonical_path, item_id_by_server):
    return {
        "servers": servers,
        "class": f"media_preview_generator.servers.{vendor}.{vendor.title()}Server",
        "resolved": remote_path,
        "payload": payload,
        "expect": {"kind": vendor, "canonical_path": canonical_path, "item_id_by_server": item_id_by_server},
    }


def _jellyfin_added(item_id):
    return {"NotificationType": "ItemAdded", "ItemId": item_id, "ItemType": "Episode", "ServerId": "jelly-1"}


def _emby_new(server_id):
    return {"Event": "library.new", "Item": {"Id": "em-42"}, "Server": {"Id": server_id}}


_ITEM_ID_WEBHOOKS = {
    # No server has a saved identity, so the payload's ServerId matches nothing and the only Jellyfin server is used.
    "jellyfin-only-server-without-an-identity": _case(
        "jellyfin",
        [_server("jelly-1", "jellyfin", "/data/tv")],
        "/data/tv/Show/S01E01.mkv",
        _jellyfin_added("jf-42"),
        "/data/tv/Show/S01E01.mkv",
        {"jelly-1": "jf-42"},
    ),
    # A webhook carries an item-id hint, and the hint is authoritative over the registry's library-prefix matcher,
    # so a path outside every library root is still dispatched.
    "jellyfin-path-outside-libraries": _case(
        "jellyfin",
        [_server("jelly-1", "jellyfin", "/data/tv")],
        "/somewhere/else/foo.mkv",
        _jellyfin_added("jf-99"),
        "/somewhere/else/foo.mkv",
        {"jelly-1": "jf-99"},
    ),
    "jellyfin-path-mapping": _case(
        "jellyfin",
        [
            _server(
                "jelly-1",
                "jellyfin",
                "/jf/data/tv",
                path_mappings=[{"remote_prefix": "/jf/data", "local_prefix": "/local/data"}],
            )
        ],
        "/jf/data/tv/Foo/S01E01.mkv",
        _jellyfin_added("jf-1"),
        "/local/data/tv/Foo/S01E01.mkv",
        {"jelly-1": "jf-1"},
    ),
    "emby-library-new-path-mapping": _case(
        "emby",
        [_server("emby-1", "emby", "/em/movies", path_mappings=[{"remote_prefix": "/em", "local_prefix": "/data"}])],
        "/em/movies/Foo.mkv",
        _emby_new("emby-1"),
        "/data/movies/Foo.mkv",
        {"emby-1": "em-42"},
    ),
    # Two Emby servers: the payload's Server.Id picks the right one, and the hint carries only its local id.
    "emby-two-servers-route-by-server-id": _case(
        "emby",
        [
            _server("uuid-emby-A", "emby", "/data/movies", server_identity="emby-id-A"),
            _server("uuid-emby-B", "emby", "/data/movies", server_identity="emby-id-B"),
        ],
        "/data/movies/Foo.mkv",
        _emby_new("emby-id-B"),
        "/data/movies/Foo.mkv",
        {"uuid-emby-B": "em-42"},
    ),
}


@pytest.mark.parametrize("case", _ITEM_ID_WEBHOOKS.values(), ids=_ITEM_ID_WEBHOOKS.keys())
def test_a_jellyfin_or_emby_item_id_webhook_dispatches_the_resolved_path(client, auth_headers, monkeypatch, case):
    _seed_servers(case["servers"])
    monkeypatch.setattr(
        f"{case['class']}.resolve_item_to_remote_paths", lambda self, item_id: [(item_id, case["resolved"])]
    )

    with patch(
        "media_preview_generator.web.webhooks.create_vendor_webhook_job",
        return_value="job-fake-12345678",
    ) as proc:
        response = client.post(
            "/api/webhooks/incoming",
            headers={**auth_headers, "Content-Type": "application/json"},
            data=json.dumps(case["payload"]),
        )

    assert response.status_code == 202
    proc.assert_called_once()
    body = response.get_json()
    expect = case["expect"]
    assert (body["status"], body["kind"]) == ("queued", expect["kind"])
    assert proc.call_args.kwargs["canonical_path"] == expect["canonical_path"]
    assert proc.call_args.kwargs["item_id_by_server"] == expect["item_id_by_server"]


_NO_DISPATCH_VENDORS = {
    "jellyfin": {
        "server": _server("jelly-1", "jellyfin", "/data/tv"),
        "class": "media_preview_generator.servers.jellyfin.JellyfinServer",
        "item_id": "jf-1",
        "irrelevant": {"NotificationType": "PlaybackStart", "ItemId": "x", "ServerId": "jelly-1"},
        "added": {"NotificationType": "ItemAdded", "ItemId": "jf-1", "ItemType": "Episode", "ServerId": "jelly-1"},
    },
    "emby": {
        "server": _server("emby-1", "emby", "/em/movies"),
        "class": "media_preview_generator.servers.emby.EmbyServer",
        "item_id": "em-1",
        "irrelevant": {"Event": "playback.start", "Item": {"Id": "x"}, "Server": {"Id": "emby-1"}},
        "added": {"Event": "library.new", "Item": {"Id": "em-1"}, "Server": {"Id": "emby-1"}},
    },
}


def _not_indexed(self, item_id):
    return []


def _unreachable(self, item_id):
    raise RuntimeError("vendor api unreachable")


@pytest.mark.parametrize("vendor", sorted(_NO_DISPATCH_VENDORS))
class TestVendorWebhookAcceptedWithoutADispatch:
    """A well-formed Jellyfin or Emby webhook that leads to no work is accepted (202), so the sender doesn't retry."""

    @staticmethod
    def _post(client, auth_headers, payload):
        with patch("media_preview_generator.web.webhooks.create_vendor_webhook_job") as proc:
            response = client.post(
                "/api/webhooks/incoming",
                headers={**auth_headers, "Content-Type": "application/json"},
                data=json.dumps(payload),
            )
        return response, proc

    @pytest.mark.parametrize("resolution", ["no path", "lookup raises"])
    def test_an_item_that_cannot_be_resolved_is_not_dispatched(
        self, client, auth_headers, monkeypatch, vendor, resolution
    ):
        spec = _NO_DISPATCH_VENDORS[vendor]
        _seed_servers([spec["server"]])
        resolve, reason = {
            "no path": (
                _not_indexed,
                f"{vendor} item {spec['item_id']!r} could not be resolved to a path (it may not be indexed yet)",
            ),
            "lookup raises": (_unreachable, "resolve_item_to_remote_paths failed: vendor api unreachable"),
        }[resolution]
        monkeypatch.setattr(f"{spec['class']}.resolve_item_to_remote_paths", resolve)

        response, proc = self._post(client, auth_headers, spec["added"])

        assert response.status_code == 202
        assert response.get_json()["reason"] == reason
        proc.assert_not_called()

    def test_an_irrelevant_event_is_ignored(self, client, auth_headers, vendor):
        spec = _NO_DISPATCH_VENDORS[vendor]
        _seed_servers([spec["server"]])

        response, proc = self._post(client, auth_headers, spec["irrelevant"])

        assert response.status_code == 202
        assert response.get_json()["status"] == "ignored"
        proc.assert_not_called()


class TestPlexWebhook:
    """Assert that for a Plex-native multipart webhook, the resulting
    ``item_id_by_server`` value is the BARE ratingKey, NOT the URL form
    ``/library/metadata/<id>``. This is the router-layer site of the URL-form
    bug: if ``parse_webhook`` ever again stores the URL form here, downstream
    ``PlexBundleAdapter.compute_output_paths`` builds
    ``/library/metadata//library/metadata/<id>/tree`` → 404 → silent
    "skipped_not_indexed" lie on every Sonarr/Radarr → Plex webhook for days.
    """

    def _seed_plex_server(self):
        _seed_servers([_server("plex-1", "plex", "/data/movies")])

    def test_item_id_by_server_is_bare_rating_key(self, client, auth_headers, monkeypatch):
        """Plex webhook -> router stores BARE ratingKey in item_id_by_server."""
        from media_preview_generator.servers.plex import PlexServer

        self._seed_plex_server()
        # The stub hands back the id it was given, so what parse_webhook produced reaches the assertion.
        monkeypatch.setattr(
            PlexServer,
            "webhook_item_files",
            lambda self, item_id: ([(item_id, "/data/movies/Foo.mkv")], {}),
        )

        plex_payload = {
            "event": "library.new",
            "Metadata": {
                "ratingKey": "557676",
                "title": "Foo",
                "type": "movie",
            },
        }
        with patch(
            "media_preview_generator.web.webhooks.create_vendor_webhook_job",
            return_value="job-fake-12345678",
        ) as proc:
            response = client.post(
                "/api/webhooks/incoming",
                headers=auth_headers,
                data={"payload": json.dumps(plex_payload)},
                content_type="multipart/form-data",
            )

        assert response.status_code == 202, response.get_data(as_text=True)
        assert response.get_json()["kind"] == "plex"
        assert response.get_json()["status"] == "queued"
        # The sender gave an id. Whoever holds the webhook secret could count through them, so no path goes back.
        assert "/data/" not in response.get_data(as_text=True)
        proc.assert_called_once()
        item_id_by_server = proc.call_args.kwargs["item_id_by_server"]
        assert item_id_by_server == {"plex-1": "557676"}, (
            f"expected bare ratingKey, got {item_id_by_server!r}. "
            "URL form like '/library/metadata/557676' would double-prefix downstream."
        )

    def test_multi_version_webhook_fans_out_one_job_per_version(self, client, auth_headers, monkeypatch):
        """A native webhook for a MULTI-version item must dispatch one Job per
        version (the webhook analog of the #268 scan fix). Single-version
        responses are unchanged; only multi-version returns an aggregate.
        """
        from media_preview_generator.servers.plex import PlexServer

        self._seed_plex_server()
        # Two versions resolved for the one ratingKey (1080p + 4K), bare id each.
        monkeypatch.setattr(
            PlexServer,
            "webhook_item_files",
            lambda self, item_id: (
                [("557676", "/data/movies/Foo-1080p.mkv"), ("557676", "/data/movies/Foo-2160p.mkv")],
                {},
            ),
        )
        plex_payload = {"event": "library.new", "Metadata": {"ratingKey": "557676", "title": "Foo", "type": "movie"}}

        with patch(
            "media_preview_generator.web.webhooks.create_vendor_webhook_job",
            side_effect=["job-aaaa1111", "job-bbbb2222"],
        ) as proc:
            response = client.post(
                "/api/webhooks/incoming",
                headers=auth_headers,
                data={"payload": json.dumps(plex_payload)},
                content_type="multipart/form-data",
            )

        assert response.status_code == 202, response.get_data(as_text=True)
        body = response.get_json()
        assert body["status"] == "queued"
        assert body["version_count"] == 2
        assert len(body["jobs"]) == 2
        # The sender gave an id. Whoever holds the webhook secret could count through them, so no path goes back.
        assert "/data/" not in response.get_data(as_text=True)
        # One create call per version, each with that version's distinct path.
        assert proc.call_count == 2
        dispatched_paths = {c.kwargs["canonical_path"] for c in proc.call_args_list}
        assert dispatched_paths == {"/data/movies/Foo-1080p.mkv", "/data/movies/Foo-2160p.mkv"}
        # Each version forwards the bare-ratingKey hint (load-bearing for
        # the bundle-hash / off-media GUID selection downstream).
        for c in proc.call_args_list:
            assert c.kwargs["item_id_by_server"] == {"plex-1": "557676"}

    def test_non_library_new_event_returns_202(self, client, auth_headers):
        """Playback-state events (media.play etc.) must NOT dispatch."""
        self._seed_plex_server()
        plex_payload = {"event": "media.play", "Metadata": {"ratingKey": "1"}}
        with patch(
            "media_preview_generator.web.webhooks.create_vendor_webhook_job",
            return_value="job-fake-12345678",
        ) as proc:
            response = client.post(
                "/api/webhooks/incoming",
                headers=auth_headers,
                data={"payload": json.dumps(plex_payload)},
                content_type="multipart/form-data",
            )

        # router treats parse_webhook -> None as "irrelevant", returning 202 not 200.
        assert response.status_code == 202, response.get_data(as_text=True)
        proc.assert_not_called()


class TestPathFirstWebhook:
    def test_simple_path_dispatch(self, client, auth_headers):
        with patch(
            "media_preview_generator.web.webhooks.create_vendor_webhook_job",
            return_value="job-fake-12345678",
        ) as proc:
            response = client.post(
                "/api/webhooks/incoming",
                headers={**auth_headers, "Content-Type": "application/json"},
                data=json.dumps({"path": "/data/tv/Show/S01E01.mkv"}),
            )

        assert response.status_code == 202
        body = response.get_json()
        assert body["kind"] == "path"
        assert proc.call_count == 1, f"expected exactly one job creation, got {proc.call_count}"

        # Pin the kwargs the SUT controls — that the path the user posted
        # round-trips into ``canonical_path`` and that the originator
        # ``source`` is the path-first kind, not (e.g.) an autodetected
        # vendor that would change retry/de-dup semantics downstream.
        call = proc.call_args
        assert call.kwargs["source"] == "path", (
            f"path-first webhooks must dispatch with source='path'; got {call.kwargs.get('source')!r}"
        )
        assert call.kwargs["canonical_path"] == "/data/tv/Show/S01E01.mkv", (
            f"posted path must reach create_vendor_webhook_job verbatim; "
            f"got canonical_path={call.kwargs.get('canonical_path')!r}"
        )
        # No vendor item-id hints for raw path-first dispatch.
        assert call.kwargs.get("item_id_by_server") in ({}, None), (
            f"path-first dispatch should carry no item_id hints; got {call.kwargs.get('item_id_by_server')!r}"
        )


class TestWebhookPrefixTranslationReachesOwnerCheck:
    """The router has no ownership pre-flight of its own: every payload with a path goes to the job core.

    A check of the RAW payload path, without ``webhook_prefixes``, would let an install that translates
    ``/data/tv`` to ``/mnt/data/tv`` get a 202 and nothing happen. The job core, which applies the prefixes,
    decides whether a job is made.
    """

    def test_webhook_with_remote_form_path_and_prefix_mapping_is_dispatched(self, client, auth_headers):
        """The path as the sender sees it (``/data/tv``) is under no library; the job core translates it."""
        _seed_servers(
            [
                _server(
                    "plex-1",
                    "plex",
                    libraries=[{"id": "1", "name": "TV", "enabled": True}],
                    path_mappings=[
                        {"remote_prefix": "/data/tv", "local_prefix": "/mnt/data/tv", "webhook_prefixes": ["/data/tv"]}
                    ],
                )
            ]
        )

        with patch(
            "media_preview_generator.web.webhooks.create_vendor_webhook_job",
            return_value="job-fake-87654321",
        ) as proc:
            response = client.post(
                "/api/webhooks/incoming",
                headers={**auth_headers, "Content-Type": "application/json"},
                data=json.dumps({"path": "/data/tv/Show/S01E01.mkv"}),
            )

        assert response.status_code == 202, response.get_data(as_text=True)
        body = response.get_json()
        assert (body["status"], body["kind"], bool(body["job_id"])) == ("queued", "path", True)
        proc.assert_called_once()
        assert proc.call_args.kwargs["canonical_path"] == "/data/tv/Show/S01E01.mkv"

    def test_webhook_for_a_path_no_library_holds_makes_no_job(self, client, auth_headers):
        _seed_servers(
            [
                _server(
                    "plex-1",
                    "plex",
                    libraries=[{"id": "1", "name": "TV", "enabled": True}],
                    path_mappings=[{"remote_prefix": "/somewhere/else", "local_prefix": "/mnt/elsewhere"}],
                )
            ]
        )

        response = client.post(
            "/api/webhooks/incoming",
            headers={**auth_headers, "Content-Type": "application/json"},
            data=json.dumps({"path": "/random/path/x.mkv"}),
        )

        assert response.status_code == 202
        body = response.get_json()
        assert body["status"] == "ignored"
        assert body["message"] == "No job created: no feature is on for this file's library, or no library holds it."
        assert get_job_manager().get_all_jobs() == []


class TestUnknownPayload:
    def test_returns_400(self, client, auth_headers):
        """An unknown payload returns 400 with a body saying why."""
        response = client.post(
            "/api/webhooks/incoming",
            headers={**auth_headers, "Content-Type": "application/json"},
            data=json.dumps({"random": "noise"}),
        )
        assert response.status_code == 400
        body = response.get_json() or {}
        assert body.get("status") == "ignored", f"Expected body.status=='ignored'; got {body!r}"
        reason = body.get("reason") or ""
        assert "unrecognised" in reason or "payload matches no known server type" in reason, (
            f"Expected body.reason to identify the unrecognised payload; got {reason!r}"
        )


class TestPerServerFallback:
    def test_returns_404_for_unconfigured_server(self, client, auth_headers):
        """An unconfigured server returns 404 naming the missing server id."""
        _seed_servers([])
        response = client.post(
            "/api/webhooks/server/nope",
            headers={**auth_headers, "Content-Type": "application/json"},
            data=json.dumps({"path": "/x.mkv"}),
        )
        assert response.status_code == 404
        body = response.get_json() or {}
        assert body.get("status") == "ignored", f"Expected body.status=='ignored'; got {body!r}"
        reason = body.get("reason") or ""
        assert "nope" in reason and "not configured" in reason, (
            f"Expected body.reason to name the unconfigured server 'nope' and 'not configured'; got {reason!r}"
        )

    @pytest.mark.parametrize("case", ["webhooks off", "unreadable body"])
    def test_a_delivery_to_an_unconfigured_server_isnt_listed_as_sent_to_every_server(self, client, auth_headers, case):
        _seed_servers([])
        get_settings_manager().set("webhook_enabled", case != "webhooks off")
        webhook_history.webhook_history.clear()

        client.post(
            "/api/webhooks/server/nope",
            headers={**auth_headers, "Content-Type": "application/json"},
            data=json.dumps({"path": "/x.mkv"}) if case == "webhooks off" else "not json",
        )

        assert [row.get("server_id") for row in webhook_history.webhook_history] == ["nope"]

    def test_per_server_url_pins_dispatch_to_one_server(self, client, auth_headers):
        """Posting to /api/webhooks/server/<id> must scope dispatch to
        only that server, even when sibling servers also own the path.

        Without ``server_id_filter`` a Plex+Jellyfin install would publish
        twice for the same webhook — surprising given the URL's intent.
        """
        _seed_servers([_server("plex-A", "plex", "/data/movies"), _server("jelly-1", "jellyfin", "/data/movies")])

        with patch(
            "media_preview_generator.web.webhooks.create_vendor_webhook_job",
            return_value="job-fake-12345678",
        ) as proc:
            response = client.post(
                "/api/webhooks/server/plex-A",
                headers={**auth_headers, "Content-Type": "application/json"},
                data=json.dumps({"path": "/data/movies/Foo.mkv"}),
            )

        assert response.status_code == 202
        proc.assert_called_once()
        assert proc.call_args.kwargs["server_id_filter"] == "plex-A"

    def test_per_server_url_pins_every_version_of_a_multi_version_item(self, client, auth_headers, monkeypatch):
        """Per-server pinning must hold for EVERY version of a multi-version
        item — not just the first. Guards the fan-out from dropping
        server_id_filter on the 2nd+ version (the highest-risk regression)."""
        from media_preview_generator.servers.plex import PlexServer

        _seed_servers([_server("plex-A", "plex", "/data/movies")])
        monkeypatch.setattr(
            PlexServer,
            "webhook_item_files",
            lambda self, item_id: (
                [("557676", "/data/movies/Foo-1080p.mkv"), ("557676", "/data/movies/Foo-2160p.mkv")],
                {},
            ),
        )
        plex_payload = {"event": "library.new", "Metadata": {"ratingKey": "557676", "title": "Foo", "type": "movie"}}

        with patch(
            "media_preview_generator.web.webhooks.create_vendor_webhook_job",
            side_effect=["job-a", "job-b"],
        ) as proc:
            response = client.post(
                "/api/webhooks/server/plex-A",
                headers=auth_headers,
                data={"payload": json.dumps(plex_payload)},
                content_type="multipart/form-data",
            )

        assert response.status_code == 202, response.get_data(as_text=True)
        assert proc.call_count == 2
        # EVERY version's job must carry the pin — not just the first.
        assert all(c.kwargs["server_id_filter"] == "plex-A" for c in proc.call_args_list)

    def test_jellyfin_item_id_webhook_fans_out_with_distinct_guids(self, client, auth_headers, monkeypatch):
        """Router × Jellyfin multi-version: each version dispatched with its OWN
        MediaSource GUID hint (off-media keys on it)."""
        from media_preview_generator.servers.jellyfin import JellyfinServer

        _seed_servers([_server("jelly-1", "jellyfin", "/data/movies")])
        monkeypatch.setattr(
            JellyfinServer,
            "resolve_item_to_remote_paths",
            lambda self, item_id: [("9895", "/data/movies/Multi-2160p.mkv"), ("afc0", "/data/movies/Multi-1080p.mkv")],
        )
        payload = {"NotificationType": "ItemAdded", "ItemId": "9895", "ItemType": "Movie"}

        with patch(
            "media_preview_generator.web.webhooks.create_vendor_webhook_job",
            side_effect=["job-a", "job-b"],
        ) as proc:
            response = client.post(
                "/api/webhooks/incoming",
                headers={**auth_headers, "Content-Type": "application/json"},
                data=json.dumps(payload),
            )

        assert response.status_code == 202, response.get_data(as_text=True)
        assert proc.call_count == 2
        hints = {frozenset(c.kwargs["item_id_by_server"].items()) for c in proc.call_args_list}
        assert hints == {frozenset({"jelly-1": "9895"}.items()), frozenset({"jelly-1": "afc0"}.items())}

    def test_universal_url_does_not_pin_dispatch(self, client, auth_headers):
        """Sanity: the universal /api/webhooks/incoming endpoint should
        NOT pass a ``server_id_filter`` — that's the per-server URL's job.
        """
        _seed_servers([_server("plex-A", "plex", "/data/movies")])

        with patch(
            "media_preview_generator.web.webhooks.create_vendor_webhook_job",
            return_value="job-fake-12345678",
        ) as proc:
            response = client.post(
                "/api/webhooks/incoming",
                headers={**auth_headers, "Content-Type": "application/json"},
                data=json.dumps({"path": "/data/movies/Foo.mkv"}),
            )

        assert response.status_code == 202
        proc.assert_called_once()
        assert proc.call_args.kwargs.get("server_id_filter") is None


class TestServerIdentityRouting:
    """Verify multi-server-of-same-vendor routing uses the captured
    ``server_identity`` rather than the locally-generated UUID.

    Two Jellyfin servers configured; only the one whose
    ``server_identity`` matches the inbound payload's ``ServerId``
    should receive the dispatch.
    """

    def test_inbound_jellyfin_routes_to_matching_identity(self, client, auth_headers, monkeypatch):
        _seed_servers(
            [
                _server("uuid-jelly-A", "jellyfin", "/data/tv", server_identity="jf-server-id-A"),
                _server("uuid-jelly-B", "jellyfin", "/data/tv", server_identity="jf-server-id-B"),
            ]
        )

        from media_preview_generator.servers.jellyfin import JellyfinServer

        monkeypatch.setattr(
            JellyfinServer,
            "resolve_item_to_remote_paths",
            lambda self, item_id: [(item_id, "/data/tv/Show/S01E01.mkv")],
        )

        with patch(
            "media_preview_generator.web.webhooks.create_vendor_webhook_job",
            return_value="job-fake-12345678",
        ) as proc:
            response = client.post(
                "/api/webhooks/incoming",
                headers={**auth_headers, "Content-Type": "application/json"},
                data=json.dumps(
                    {
                        "NotificationType": "ItemAdded",
                        "ItemId": "jf-42",
                        "ItemType": "Episode",
                        "ServerId": "jf-server-id-B",
                    }
                ),
            )

        assert response.status_code == 202
        proc.assert_called_once()
        # Only the matching server's id should appear in the hint dict.
        hints = proc.call_args.kwargs["item_id_by_server"]
        assert hints == {"uuid-jelly-B": "jf-42"}

    @pytest.mark.parametrize(
        ("identities", "sent"),
        [
            (("jf-server-id-A", "jf-server-id-B"), "jf-server-id-UNKNOWN"),
            # Cloned VMs: two servers report one identity, and neither may be picked over the other.
            (("jf-cloned-id", "jf-cloned-id"), "jf-cloned-id"),
        ],
        ids=["unknown-identity", "identity-collision"],
    )
    def test_refuses_to_route_when_no_single_server_matches(self, client, auth_headers, identities, sent):
        _seed_servers(
            [_server(f"uuid-jelly-{n}", "jellyfin", server_identity=identity) for n, identity in enumerate(identities)]
        )

        with patch("media_preview_generator.web.webhooks.create_vendor_webhook_job") as proc:
            response = client.post(
                "/api/webhooks/incoming",
                headers={**auth_headers, "Content-Type": "application/json"},
                data=json.dumps(
                    {"NotificationType": "ItemAdded", "ItemId": "jf-42", "ItemType": "Episode", "ServerId": sent}
                ),
            )

        assert response.status_code == 202
        assert response.get_json()["reason"] == "could not match jellyfin webhook to a configured server"
        proc.assert_not_called()


class TestAuth:
    def test_missing_token_rejected(self, client):
        response = client.post(
            "/api/webhooks/incoming",
            headers={"Content-Type": "application/json"},
            data=json.dumps({"path": "/x.mkv"}),
        )
        # webhooks.authenticate_webhook returns 401 on missing token (never 403);
        # tightened from `in (401, 403)` so a regression that flips to a different
        # status (e.g. silent 200) can't slip through.
        assert response.status_code == 401, response.status_code
        body = response.get_json() or {}
        assert "Authentication required" in (body.get("error") or "")


class TestPayloadSizeLimit:
    """Webhook bodies cap at MAX_CONTENT_LENGTH (1 MiB) to thwart DoS."""

    def test_oversized_payload_returns_413(self, client, auth_headers):
        """An oversized payload returns 413 with a body naming the size limit."""
        # 2 MiB JSON blob — well over the 1 MiB cap.
        oversized = json.dumps({"path": "/x.mkv", "junk": "A" * (2 * 1024 * 1024)})
        response = client.post(
            "/api/webhooks/incoming",
            headers={**auth_headers, "Content-Type": "application/json"},
            data=oversized,
        )
        assert response.status_code == 413, response.status_code
        body_text = response.get_data(as_text=True).lower()
        assert "request entity too large" in body_text or "exceeds the capacity" in body_text or "413" in body_text, (
            f"413 body did not identify the size-limit cause: {body_text[:300]!r}"
        )

    def test_normal_size_payload_is_accepted(self, client, auth_headers):
        """Sanity: a small (real-world-sized) payload still gets through.

        The job core, mocked here, decides whether a Job is made; this
        asserts the routing decision (status=queued) without spinning up a
        real worker thread.

        Tightened from `in (200, 202)` so a regression that returns the
        wrong code is caught immediately.
        """
        normal = json.dumps({"path": "/data/movies/Test/Test.mkv"})
        with patch(
            "media_preview_generator.web.webhooks.create_vendor_webhook_job",
            return_value="job-fake-12345678",
        ):
            response = client.post(
                "/api/webhooks/incoming",
                headers={**auth_headers, "Content-Type": "application/json"},
                data=normal,
            )
        assert response.status_code == 202, response.status_code
        body = response.get_json() or {}
        assert body.get("status") == "queued", body


_DISABLED_CASES = pytest.mark.parametrize(
    "vendor,server_id,seed,payload_body,is_multipart",
    [
        (
            "emby",
            "emby-1",
            _server("emby-1", "emby", "/em/movies", enabled=False),
            {"Event": "library.new", "Item": {"Id": "em-42"}, "Server": {"Id": "emby-1"}},
            False,
        ),
        (
            "jellyfin",
            "jelly-1",
            _server("jelly-1", "jellyfin", "/data/tv", enabled=False),
            {"NotificationType": "ItemAdded", "ItemId": "jf-1", "ItemType": "Episode", "ServerId": "jelly-1"},
            False,
        ),
        (
            "plex",
            "plex-1",
            _server("plex-1", "plex", "/data/movies", enabled=False),
            {"event": "library.new", "Metadata": {"ratingKey": "557676", "title": "Foo", "type": "movie"}},
            True,
        ),
    ],
    ids=["emby", "jellyfin", "plex"],
)


class TestDisabledServerWebhooks:
    """No webhook entry point acts for a disabled server, including the only configured server of its type.

    Each test asserts no ``create_vendor_webhook_job`` call and a 202 whose body says why.
    """

    @pytest.mark.parametrize("per_server_url", [False, True], ids=["universal-url", "per-server-url"])
    @_DISABLED_CASES
    def test_a_disabled_server_gets_no_webhook_job(
        self, client, auth_headers, vendor, server_id, seed, payload_body, is_multipart, per_server_url
    ):
        """The per-server URL must honour the disable switch for every vendor: Plex, Emby and Jellyfin share the
        ``webhook_per_server`` route, but a per-vendor special case could regress one alone. It answers 202, not 404:
        the server exists, it is only paused, and the reason says so."""
        _seed_servers([seed])
        url = f"/api/webhooks/server/{server_id}" if per_server_url else "/api/webhooks/incoming"

        with patch(
            "media_preview_generator.web.webhooks.create_vendor_webhook_job",
            return_value="job-should-not-be-created",
        ) as proc:
            if is_multipart:
                response = client.post(
                    url,
                    headers=auth_headers,
                    data={"payload": json.dumps(payload_body)},
                    content_type="multipart/form-data",
                )
            else:
                response = client.post(
                    url,
                    headers={**auth_headers, "Content-Type": "application/json"},
                    data=json.dumps(payload_body),
                )

        assert response.status_code == 202, response.get_data(as_text=True)
        body = response.get_json() or {}
        assert body.get("status") == "ignored", body
        if per_server_url:
            assert body.get("reason") == "server is disabled", body
        else:
            # The reason tells "no enabled server matches" (mis-config) apart from "playback event" (expected).
            assert f"match {vendor}" in (body.get("reason") or ""), body
        assert proc.call_count == 0, f"A disabled {vendor} server must not receive a webhook job"


class TestMasterSwitchGatesRouter:
    """ "Enable webhook processing" is the master switch for every incoming webhook.

    The UI and docs call it that, and the Sonarr/Radarr/Plex/Custom receivers
    honour it; the router (Plex Direct, Emby, Jellyfin, the per-server URL)
    has to as well, before it spends a vendor API call resolving the item.
    """

    _EMBY = _server("emby-1", "emby", "/data/tv")
    _JELLYFIN = _server("jelly-1", "jellyfin", "/data/tv")

    @pytest.mark.parametrize(
        "url, payload",
        [
            ("/api/webhooks/incoming", {"path": "/data/tv/Show/S01E01.mkv"}),
            (
                "/api/webhooks/incoming",
                {"NotificationType": "ItemAdded", "ItemId": "jf-42", "ItemType": "Episode", "ServerId": "jelly-1"},
            ),
            ("/api/webhooks/server/emby-1", {"path": "/data/tv/Show/S01E01.mkv"}),
        ],
        ids=["incoming-path", "incoming-jellyfin", "per-server"],
    )
    def test_no_job_when_webhooks_disabled(self, client, auth_headers, monkeypatch, url, payload):
        _seed_servers([self._EMBY, self._JELLYFIN])
        get_settings_manager().set("webhook_enabled", False)
        from media_preview_generator.servers.jellyfin import JellyfinServer

        resolve_calls = []
        monkeypatch.setattr(
            JellyfinServer,
            "resolve_item_to_remote_paths",
            lambda self, item_id: resolve_calls.append(item_id) or [(item_id, "/data/tv/Show/S01E01.mkv")],
        )

        with patch(
            "media_preview_generator.web.webhooks.create_vendor_webhook_job", return_value="job-must-not-exist"
        ) as proc:
            response = client.post(url, headers=auth_headers, json=payload)

        assert response.status_code == 202, response.get_data(as_text=True)
        body = response.get_json()
        assert body["status"] == "ignored"
        assert body["reason"] == "webhooks disabled"
        assert proc.call_count == 0
        assert resolve_calls == []

    @pytest.mark.parametrize("url", ["/api/webhooks/incoming", "/api/webhooks/server/emby-1"])
    @pytest.mark.parametrize(
        ("body", "rows"),
        [
            ({"Event": "library.new", "Server": {"Id": "emby-own-id"}, "Item": {"Id": "7"}}, ["disabled"]),
            ({"path": "/data/tv/Show/S01E01.mkv"}, ["disabled"]),
            ({"Event": "playback.start", "Server": {"Id": "emby-own-id"}, "Item": {"Id": "7"}}, []),
            ({"Event": "playback.pause", "Server": {"Id": "emby-own-id"}, "Item": {"Id": "7"}}, []),
        ],
        ids=["new-item", "path", "play", "pause"],
    )
    def test_only_a_delivery_that_would_have_queued_a_job_gets_a_history_row(
        self, client, auth_headers, url, body, rows
    ):
        _seed_servers([_server("emby-1", "emby", "/data/tv", server_identity="emby-own-id")])
        get_settings_manager().set("webhook_enabled", False)
        webhook_history.webhook_history.clear()

        response = client.post(url, headers=auth_headers, json=body)

        assert response.get_json()["reason"] == "webhooks disabled"
        assert [row["status"] for row in webhook_history.webhook_history] == rows

    def test_job_created_when_webhooks_enabled(self, client, auth_headers):
        _seed_servers([self._EMBY])
        get_settings_manager().set("webhook_enabled", True)

        with patch(
            "media_preview_generator.web.webhooks.create_vendor_webhook_job", return_value="job-fake-12345678"
        ) as proc:
            response = client.post(
                "/api/webhooks/server/emby-1", headers=auth_headers, json={"path": "/data/tv/Show/S01E01.mkv"}
            )

        assert response.status_code == 202
        assert proc.call_args.kwargs["canonical_path"] == "/data/tv/Show/S01E01.mkv"
        assert proc.call_args.kwargs["server_id_filter"] == "emby-1"


_VENDOR_PAYLOADS = {
    "plex": {"event": "library.new", "Metadata": {"ratingKey": "42", "title": "Foo", "type": "movie"}},
    "emby": {"Event": "library.new", "Item": {"Id": "42"}, "Server": {"Id": "vendor-server-id"}},
    "jellyfin": {"NotificationType": "ItemAdded", "ItemId": "42", "ItemType": "Movie"},
}


def _vendor_server(vendor: str, server_id: str, local_prefix: str) -> dict:
    return _server(
        server_id, vendor, "/em/movies", path_mappings=[{"remote_prefix": "/em", "local_prefix": local_prefix}]
    )


def _post_vendor_payload(client, auth_headers, url: str, vendor: str):
    payload = _VENDOR_PAYLOADS[vendor]
    if vendor == "plex":
        return client.post(
            url, headers=auth_headers, data={"payload": json.dumps(payload)}, content_type="multipart/form-data"
        )
    return client.post(url, headers={**auth_headers, "Content-Type": "application/json"}, data=json.dumps(payload))


@pytest.fixture
def _resolve_every_vendor_item(monkeypatch):
    from media_preview_generator.servers.emby import EmbyServer
    from media_preview_generator.servers.jellyfin import JellyfinServer
    from media_preview_generator.servers.plex import PlexServer

    for server_class in (EmbyServer, JellyfinServer):
        monkeypatch.setattr(
            server_class, "resolve_item_to_remote_paths", lambda self, item_id: [(item_id, "/em/movies/Foo.mkv")]
        )
    monkeypatch.setattr(PlexServer, "webhook_item_files", lambda self, item_id: ([(item_id, "/em/movies/Foo.mkv")], {}))


@pytest.mark.usefixtures("_resolve_every_vendor_item")
class TestPerServerUrlMatrix:
    """The per-server URL names our own server id: it must pick that server for every vendor, and refuse a payload
    from another vendor, whatever the vendor-reported identity says."""

    @pytest.mark.parametrize("vendor", ["plex", "emby", "jellyfin"])
    def test_picks_the_named_server_of_two_with_the_same_vendor(self, client, auth_headers, vendor):
        _seed_servers([_vendor_server(vendor, f"{vendor}-1", "/one"), _vendor_server(vendor, f"{vendor}-2", "/two")])

        with patch(
            "media_preview_generator.web.webhooks.create_vendor_webhook_job", return_value="job-fake-12345678"
        ) as proc:
            response = _post_vendor_payload(client, auth_headers, f"/api/webhooks/server/{vendor}-2", vendor)

        assert response.status_code == 202, response.get_data(as_text=True)
        proc.assert_called_once()
        assert proc.call_args.kwargs["server_id_filter"] == f"{vendor}-2"
        assert proc.call_args.kwargs["canonical_path"] == "/two/movies/Foo.mkv"

    @pytest.mark.parametrize(
        ("payload_vendor", "url_vendor"),
        [(p, u) for p in ("plex", "emby", "jellyfin") for u in ("plex", "emby", "jellyfin") if p != u],
    )
    def test_ignores_a_payload_from_another_vendor(self, client, auth_headers, payload_vendor, url_vendor):
        _seed_servers([_vendor_server(url_vendor, "target", "/one")])

        with patch("media_preview_generator.web.webhooks.create_vendor_webhook_job") as proc:
            response = _post_vendor_payload(client, auth_headers, "/api/webhooks/server/target", payload_vendor)

        assert response.status_code == 202, response.get_data(as_text=True)
        assert response.get_json()["reason"] == f"could not match {payload_vendor} webhook to a configured server"
        proc.assert_not_called()


_DOT_DOT_PATHS = {
    "dot-dot": ("/media/movies/../../srv/other/x.mkv", "/srv/other/x.mkv"),
    # Backslashes become slashes before the path is normalised, so these dots are collapsed too.
    "backslash-dot-dot": ("/media/movies/a\\..\\..\\..\\srv\\x.mkv", "/srv/x.mkv"),
}


@pytest.mark.parametrize(("sent", "opened"), _DOT_DOT_PATHS.values(), ids=_DOT_DOT_PATHS.keys())
@pytest.mark.parametrize(
    ("url", "body"),
    [
        ("/api/webhooks/incoming", lambda path: {"path": path}),
        ("/api/webhooks/server/emby-1", lambda path: {"path": path}),
        (
            "/api/webhooks/incoming",
            lambda path: {"eventType": "Download", "movie": {"title": "X"}, "movieFile": {"path": path}},
        ),
        ("/api/webhooks/custom", lambda path: {"file_path": path}),
    ],
    ids=["incoming", "per-server", "incoming-radarr", "custom"],
)
def test_a_webhook_path_cannot_climb_out_of_a_library(client, auth_headers, sent, opened, url, body):
    """The path checked against the libraries is the one the job opens, so ``..`` can't pass as inside a library."""
    _seed_servers([_server("emby-1", "emby", "/media/movies")])

    client.post(url, headers={**auth_headers, "Content-Type": "application/json"}, data=json.dumps(body(sent)))

    stored = [p for job in get_job_manager().get_all_jobs() for p in job.config.get("webhook_paths") or []]
    assert [p for p in stored if p.startswith("/media/movies")] == []
    queued = [p for batch in webhook_batching._pending_batches.values() for p in batch.get("file_paths") or []]
    assert set(stored + queued) <= {opened}


def _post(client, auth_headers, url, body):
    return client.post(url, headers={**auth_headers, "Content-Type": "application/json"}, data=json.dumps(body))


def _queued_jobs():
    return [job.config for job in get_job_manager().get_all_jobs() if job.config.get("webhook_paths")]


_ARR_URLS = ["/api/webhooks/incoming", "/api/webhooks/server/emby-1"]


@pytest.mark.parametrize("url", _ARR_URLS)
class TestSonarrAndRadarrOnTheRouterUrls:
    """The universal and per-server URLs read a Sonarr/Radarr payload as /sonarr and /radarr do."""

    @pytest.fixture(autouse=True)
    def _emby(self, client, webhook_token):
        _seed_servers([_server("emby-1", "emby", "/data")])

    @pytest.mark.parametrize(
        "event",
        [
            {"eventType": "EpisodeFileDelete", "series": {"title": "S"}, "episodeFile": {"path": "/data/tv/a.mkv"}},
            {"eventType": "MovieFileDelete", "movie": {"title": "M"}, "movieFile": {"path": "/data/m/a.mkv"}},
            {"eventType": "Grab", "series": {"title": "S"}, "episodes": [{}]},
        ],
        ids=["episode-delete", "movie-delete", "grab"],
    )
    def test_an_event_that_imports_nothing_queues_nothing(self, client, auth_headers, url, event):
        response = _post(client, auth_headers, url, event)

        assert response.status_code == 202
        assert response.get_json()["reason"] == f"Ignored event: {event['eventType']}"
        assert _queued_jobs() == []
        assert list(webhook_history.webhook_history)[-1]["status"] == "ignored"

    def test_import_complete_queues_each_file_the_per_file_events_did_not(self, client, auth_headers, url):
        series = {"title": "Show", "path": "/data/tv/Show"}
        one = {"eventType": "Download", "series": series, "downloadId": "d1", "episodeFile": {"relativePath": "1.mkv"}}
        complete = {
            "eventType": "Download",
            "series": series,
            "downloadId": "d1",
            "episodeFiles": [{"relativePath": "1.mkv"}, {"path": "/data/tv/Show/2.mkv"}],
        }

        _post(client, auth_headers, url, one)
        response = _post(client, auth_headers, url, complete)

        assert response.get_json()["status"] == "queued"
        assert sorted(job["webhook_paths"][0] for job in _queued_jobs()) == [
            "/data/tv/Show/1.mkv",
            "/data/tv/Show/2.mkv",
        ]

    def test_import_complete_long_after_the_file_event_queues_nothing_again(self, client, auth_headers, url):
        series = {"title": "Show", "path": "/data/tv/Show"}
        one = {"eventType": "Download", "series": series, "downloadId": "d1", "episodeFile": {"relativePath": "1.mkv"}}
        complete = {
            "eventType": "Download",
            "series": series,
            "downloadId": "d1",
            "episodeFiles": [{"relativePath": "1.mkv"}],
        }
        _post(client, auth_headers, url, one)
        with webhook_batching.pending_lock:  # a slow season pack: the duplicate window is over by the summary
            webhook_batching._recent_dispatches.clear()

        response = _post(client, auth_headers, url, complete)

        assert response.get_json()["reason"] == "every file already has a job"
        assert len(_queued_jobs()) == 1

    def test_import_complete_alone_answers_for_every_file(self, client, auth_headers, url):
        body = {
            "eventType": "Download",
            "series": {"title": "Show"},
            "episodeFiles": [{"path": "/data/tv/1.mkv"}, {"path": "/data/tv/2.mkv"}],
        }

        answer = _post(client, auth_headers, url, body).get_json()

        assert (answer["status"], answer["file_count"]) == ("queued", 2)
        assert [job["canonical_path"] for job in answer["jobs"]] == ["/data/tv/1.mkv", "/data/tv/2.mkv"]

    def test_an_upgrade_passes_the_replaced_file_on_for_cleanup(self, client, auth_headers, url):
        body = {
            "eventType": "Download",
            "movie": {"title": "Movie (2020)", "folderPath": "/data/m"},
            "movieFile": {"relativePath": "new.mkv"},
            "deletedFiles": [{"relativePath": "old.mkv"}],
        }

        _post(client, auth_headers, url, body)

        [job] = _queued_jobs()
        assert job["webhook_paths"] == ["/data/m/new.mkv"]
        assert job["webhook_deleted_paths"] == ["/data/m/old.mkv"]
        assert get_job_manager().get_all_jobs()[0].library_name == "Movie (2020)"


def _plex_new(rating_key, item_type, uuid="mid-a"):
    metadata = {"ratingKey": rating_key, "type": item_type, "title": "T"}
    return {"payload": json.dumps({"event": "library.new", "Server": {"uuid": uuid}, "Metadata": metadata})}


@pytest.mark.parametrize("url", ["/api/webhooks/incoming", "/api/webhooks/server/plex-1"])
class TestPlexOnTheRouterUrls:
    @pytest.fixture(autouse=True)
    def _plex(self, client, webhook_token):
        _seed_servers([_server("plex-1", "plex", "/data", server_identity="mid-a")])

    @pytest.mark.parametrize("item_type", ["show", "season"])
    def test_a_whole_show_or_season_is_one_job_of_its_episodes(self, client, auth_headers, url, item_type):
        episodes = [("101", "/data/tv/1.mkv"), ("102", "/data/tv/2.mkv"), ("102", "/data/tv/2 4k.mkv")]

        with patch(
            "media_preview_generator.web.webhook_router.resolve_plex_files_from_rating_key",
            return_value=(episodes, "Show"),
        ) as resolve:
            response = client.post(url, headers=auth_headers, data=_plex_new("9", item_type))

        assert response.get_json()["status"] == "queued"
        resolve.assert_called_once_with("9", server_id="plex-1")
        [job] = _queued_jobs()
        assert job["webhook_paths"] == [path for _key, path in episodes]
        assert job["webhook_item_id_hints"] == {path: {"plex-1": key} for key, path in episodes}

    def test_routing_line_is_summarised(self, client, auth_headers, url, loguru_caplog):
        episodes = [(str(n), f"/data/tv/Show/E{n}.mkv") for n in range(1, 6)]

        with (
            patch(
                "media_preview_generator.web.webhook_router.resolve_plex_files_from_rating_key",
                return_value=(episodes, "Show"),
            ),
            loguru_caplog.at_level("INFO"),
        ):
            client.post(url, headers=auth_headers, data=_plex_new("9", "season"))

        lines = [r.getMessage() for r in loguru_caplog.records if r.levelname == "INFO"]
        assert [line for line in lines if "routing" in line] == [
            "Webhook router: routing plex payload to 5 file(s): E1.mkv, E2.mkv, …"
        ]
        assert not [line for line in lines if "E3.mkv" in line]

    def test_an_item_from_another_plex_server_is_ignored(self, client, auth_headers, url):
        with patch("media_preview_generator.servers.plex.PlexServer.webhook_item_files") as resolve:
            response = client.post(url, headers=auth_headers, data=_plex_new("9", "movie", uuid="mid-friend"))

        assert response.status_code == 202
        assert response.get_json()["reason"] == "sent by another Plex server"
        resolve.assert_not_called()
        assert _queued_jobs() == []


class TestDeliveriesThatQueueNothing:
    """Every ignored delivery is logged and listed in the webhook history, on both URLs."""

    @pytest.fixture(autouse=True)
    def _emby(self, client, webhook_token):
        _seed_servers([_server("emby-1", "emby", "/data", server_identity="emby-own-id")])

    @pytest.mark.parametrize("url", _ARR_URLS)
    @pytest.mark.parametrize(
        ("body", "status_code", "history"),
        [
            ({"random": 1}, 400, "ignored"),
            ({"eventType": "Test"}, 202, "test"),
            ({"Event": "library.new", "Server": {"Id": "emby-own-id"}, "Item": {}}, 202, "ignored_no_path"),
        ],
        ids=["unknown-body", "bare-test", "no-item-id"],
    )
    def test_is_answered_and_listed(self, client, auth_headers, url, body, status_code, history):
        response = _post(client, auth_headers, url, body)

        assert response.status_code == status_code
        assert list(webhook_history.webhook_history)[-1]["status"] == history
        if status_code >= 400:
            assert response.get_json()["error"]

    @pytest.mark.parametrize("url", _ARR_URLS)
    def test_playback_is_left_out_of_the_history(self, client, auth_headers, url):
        webhook_history.webhook_history.clear()

        _post(client, auth_headers, url, {"Event": "playback.start", "Server": {"Id": "emby-own-id"}})

        assert list(webhook_history.webhook_history) == []

    def test_embys_test_on_the_universal_url_marks_its_server_as_working(self, client, auth_headers):
        webhook_history._server_contact.clear()

        _post(
            client,
            auth_headers,
            "/api/webhooks/incoming",
            {"Event": "system.webhooktest", "Server": {"Id": "emby-own-id"}},
        )

        assert webhook_history.get_server_contact("emby-1")["accepted"]["detail"] == "test ping"

    def test_a_repeated_delivery_is_listed_as_a_duplicate(self, client, auth_headers):
        body = {"path": "/data/tv/a.mkv"}
        _post(client, auth_headers, "/api/webhooks/incoming", body)
        _post(client, auth_headers, "/api/webhooks/incoming", body)

        assert list(webhook_history.webhook_history)[-1]["status"] == "deduped"


@pytest.mark.parametrize(
    ("results", "status"),
    [
        (["", ""], "ignored"),
        ([None, None], "ignored_duplicate"),
        (["", None], "ignored"),
        ([None, "job-12345678"], "queued"),
    ],
    ids=["all-off", "all-duplicates", "off-and-duplicate", "one-queued"],
)
def test_the_answer_for_several_versions_sums_up_their_results(client, auth_headers, monkeypatch, results, status):
    _seed_servers([_server("jelly-1", "jellyfin", "/data", server_identity="jelly-own-id")])
    monkeypatch.setattr(
        "media_preview_generator.servers.jellyfin.JellyfinServer.resolve_item_to_remote_paths",
        lambda self, item_id: [("v1", "/data/a.mkv"), ("v2", "/data/b.mkv")],
    )
    body = {"NotificationType": "ItemAdded", "ItemId": "v1", "ItemType": "Movie", "ServerId": "jelly-own-id"}

    with patch("media_preview_generator.web.webhooks.create_vendor_webhook_job", side_effect=results):
        answer = _post(client, auth_headers, "/api/webhooks/incoming", body).get_json()

    assert answer["status"] == status
