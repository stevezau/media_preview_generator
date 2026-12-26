"""Tests for the /api/system/whats-new dismiss endpoint.

Two guarantees:

1. The dev_docker / PR-build / local-build images report non-semver
   ``current_version`` strings like ``dev@abc1234`` / ``PR-42`` /
   ``local build``. Writing those into ``last_seen_version`` would
   make every future ``parse_version(last_seen)`` raise — silently
   swallowing every release after that on the next upgrade. The
   endpoint MUST NOT do that.

2. Issue #237: pre-fix, the dismiss endpoint on a non-semver build
   was a silent no-op. The next ``GET /whats-new`` recomputed the
   same unseen list and the modal re-rendered on every Dashboard
   visit. Fix: on a non-semver build, write the MAX parseable
   release version among recent releases instead. Keeps
   ``last_seen_version`` semver-parseable AND lets the read path
   short-circuit on subsequent visits.
"""

import json
from unittest.mock import patch

import pytest

from media_preview_generator.web.release_notes import is_release

SHARED_FLASK_APP = "signed_in"
MODULE_APP_SETTINGS = {"setup_complete": True, "last_seen_version": "3.7.5"}


def _settings_manager():
    from media_preview_generator.web.settings_manager import get_settings_manager

    return get_settings_manager()


@pytest.mark.parametrize(("version", "released"), [("5.7.0", True), ("5.7.1.dev1", False), ("5.7.1.dev1+gabc", False)])
def test_only_a_release_has_an_image_tag_of_its_own(version, released):
    assert is_release(version) is released


class TestDismissWhatsNewWriteback:
    """Each cell of the version-string matrix produces different writeback behaviour."""

    # Recent-releases payload used for non-semver dismiss tests. The
    # endpoint walks this list, takes the max parseable version, and
    # writes it to ``last_seen_version`` when the running build is
    # non-semver. Issue #237 fix verification.
    _RELEASES = [
        {"version": "4.0.0", "name": "Multi-Server Support", "date": "2026-05-14"},
        {"version": "3.7.5", "name": "Multi-GPU + Webhook Polish", "date": "2026-04-22"},
        {"version": "3.7.0", "name": "Setup Health revamp", "date": "2026-03-10"},
    ]

    @pytest.fixture(autouse=True)
    def _signed_in(self, client, auth_headers):
        self.client = client
        self.headers = auth_headers

    def _post(self):
        return self.client.post("/api/system/whats-new/dismiss", headers=self.headers)

    def _patch_version(self, current: str):
        return patch(
            "media_preview_generator.web.system_info.read_version_info",
            return_value={"current_version": current, "install_type": "docker"},
        )

    def _patch_releases(self, releases):
        return patch(
            "media_preview_generator.web.routes.api_system._fetch_github_releases",
            return_value=releases,
        )

    def test_semver_release_persists(self):
        """A version number is stored as it is, without looking at the release list."""
        with self._patch_version("4.0.0"), self._patch_releases([]) as fetch:
            resp = self._post()
        assert resp.status_code == 200
        assert _settings_manager().get("last_seen_version") == "4.0.0"
        fetch.assert_not_called()

    @pytest.mark.parametrize("current", ["dev@a2d0362", "PR-42", "local build"])
    def test_a_build_without_a_version_number_persists_the_newest_release(self, current):
        """Issue #237: writing nothing here made the popup come back on every Dashboard visit."""
        with self._patch_version(current), self._patch_releases(self._RELEASES):
            resp = self._post()
        assert resp.status_code == 200
        assert _settings_manager().get("last_seen_version") == "4.0.0"

    def test_dev_build_no_releases_keeps_prior_baseline(self):
        """Offline / GitHub-blocked: ``_fetch_github_releases`` returns []
        and no bundled JSON shipped. The endpoint MUST NOT write
        anything — keep the prior baseline rather than writing an
        invalid string. Modal will re-show next visit (acceptable —
        the only alternative is making something up)."""
        with self._patch_version("dev@a2d0362"), self._patch_releases([]):
            resp = self._post()
        assert resp.status_code == 200
        assert _settings_manager().get("last_seen_version") == "3.7.5"

    def test_dev_build_only_unparseable_releases_keeps_prior_baseline(self):
        """Pathological release feed (every entry non-semver) → no write.
        Same reasoning as the no-releases case — better to no-op than
        write garbage. Bug shape #8: every cell of the dev-build matrix
        is covered, including this degenerate path."""
        with (
            self._patch_version("dev@a2d0362"),
            self._patch_releases([{"version": "dev@xyz"}, {"version": ""}, {"version": "not-semver"}]),
        ):
            resp = self._post()
        assert resp.status_code == 200
        assert _settings_manager().get("last_seen_version") == "3.7.5"

    def test_dev_build_mixed_parseable_picks_max(self):
        """Mix of parseable + unparseable: the unparseable entries must
        be skipped (not crash, not become the chosen value), and the
        max parseable wins. Order-independent.
        """
        releases = [
            {"version": "dev@something"},  # unparseable — skipped
            {"version": "3.5.0"},
            {"version": "PR-42"},  # unparseable — skipped
            {"version": "4.2.0"},  # max
            {"version": "3.7.0"},
        ]
        with self._patch_version("dev@a2d0362"), self._patch_releases(releases):
            resp = self._post()
        assert resp.status_code == 200
        assert _settings_manager().get("last_seen_version") == "4.2.0"

    def test_empty_current_version_is_noop(self):
        """No version detected → keep prior baseline, don't crash."""
        with self._patch_version(""):
            resp = self._post()
        assert resp.status_code == 200
        assert _settings_manager().get("last_seen_version") == "3.7.5"

    def test_version_unknown_sentinel_does_not_pollute(self):
        """current_version="0.0.0" / "0.0.0.dev0" are version-unknown fallbacks —
        they parse cleanly but writing them would make every real release look
        "newer" forever on the next upgrade. Keep the prior baseline AND
        don't fall through to the release-max path (otherwise an unset
        version on a dev image with releases available would still get
        overwritten — wrong)."""
        for sentinel in ("0.0.0", "0.0.0.dev0"):
            # Reset baseline between iterations.
            _settings_manager().update({"last_seen_version": "3.7.5"})
            with self._patch_version(sentinel), self._patch_releases(self._RELEASES):
                resp = self._post()
            assert resp.status_code == 200
            assert _settings_manager().get("last_seen_version") == "3.7.5", (
                f"sentinel {sentinel!r} should not be persisted; release-max path also skipped"
            )

    def test_post_release_suffix_persists(self):
        """parse_version accepts e.g. "3.7.5.post14" → write back (real release artifact)."""
        with self._patch_version("3.7.5.post14"):
            resp = self._post()
        assert resp.status_code == 200
        assert _settings_manager().get("last_seen_version") == "3.7.5.post14"

    def test_dev_build_dismiss_then_get_returns_has_new_false(self):
        """End-to-end loop verification: after a dev-build dismiss, the
        SAME conditions that previously made the modal re-render must
        now return has_new=False on the next GET. This is the actual
        user-visible behaviour issue #237 reports."""
        with self._patch_version("dev@a2d0362"), self._patch_releases(self._RELEASES):
            self._post()
            resp = self.client.get("/api/system/whats-new", headers=self.headers)
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["has_new"] is False, (
            f"After dismiss on a dev build, the modal must not re-show — got entries: {body.get('entries')}"
        )
        assert body["entries"] == []


class TestWhatsNewReadPathPoisonedLastSeen:
    """The dismiss endpoint guards against writing non-semver values, but
    older builds (pre-fix) and direct settings.json edits could leave a
    poisoned ``last_seen_version`` like ``dev@SHA`` already in place.

    On the read path, ``parse_version("dev@SHA")`` raises ``ValueError``,
    which the wrapping ``except ValueError: continue`` silently swallows —
    the user upgrading from dev → release never sees the modal. Treat any
    unparseable baseline as the "very old" sentinel so all known releases
    qualify as unseen.
    """

    _RELEASES = [
        {"version": "4.0.0", "name": "Multi-Server Support", "date": "2026-05-14", "body": "headline"},
        {"version": "3.7.5", "name": "Multi-GPU + Webhook Polish", "date": "2026-04-22", "body": "older"},
    ]

    @pytest.fixture(autouse=True)
    def _signed_in(self, client, auth_headers):
        self.client = client
        self.headers = auth_headers

    def _get(self, current_version: str, last_seen: str):
        _settings_manager().update({"last_seen_version": last_seen})
        with (
            patch(
                "media_preview_generator.web.system_info.read_version_info",
                return_value={"current_version": current_version, "install_type": "docker"},
            ),
            patch(
                "media_preview_generator.web.routes.api_system._fetch_github_releases",
                return_value=self._RELEASES,
            ),
        ):
            return self.client.get("/api/system/whats-new", headers=self.headers)

    @pytest.mark.parametrize("last_seen", ["dev@abc1234", "PR-42", "local build"])
    def test_a_stored_value_that_is_no_version_shows_every_release(self, last_seen):
        resp = self._get(current_version="4.0.0", last_seen=last_seen)
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["has_new"] is True
        assert [e["version"] for e in body["entries"]] == ["4.0.0", "3.7.5"]

    def test_semver_baseline_still_filters_correctly(self):
        """Sanity check: valid semver baseline still filters releases > baseline only."""
        resp = self._get(current_version="4.0.0", last_seen="3.7.5")
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["has_new"] is True
        assert [e["version"] for e in body["entries"]] == ["4.0.0"]

    def test_baseline_equals_current_returns_empty(self):
        """Sanity check: nothing new when last_seen == current."""
        resp = self._get(current_version="4.0.0", last_seen="4.0.0")
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["has_new"] is False
        assert body["entries"] == []


class TestReleaseNotesBundle:
    """The What's New popup must read the bundled ``release_notes.json``
    when present (no network call) and fall back to the live GitHub API
    only when the bundle is absent or unparseable."""

    def test_bundle_present_returns_bundled_entries_without_network(self, tmp_path, monkeypatch):
        from media_preview_generator.web.routes import api_system

        bundle = [
            {
                "version": "9.9.9",
                "name": "Test release",
                "date": "2030-01-01T00:00:00Z",
                "body": "test body",
                "url": "https://example.test/v9.9.9",
            }
        ]
        bundle_path = tmp_path / "release_notes.json"
        bundle_path.write_text(json.dumps(bundle))

        monkeypatch.setattr(api_system, "_RELEASE_NOTES_BUNDLE", bundle_path)
        monkeypatch.setitem(api_system._RELEASES_CACHE, "result", None)
        monkeypatch.setitem(api_system._RELEASES_CACHE, "fetched_at", 0.0)

        import requests

        def _no_network(*_args, **_kwargs):
            raise AssertionError("bundle present — must not call GitHub")

        monkeypatch.setattr(requests, "get", _no_network)

        out = api_system._fetch_github_releases()
        assert out == bundle


def _releases(*versions: str) -> list[dict]:
    return [{"version": v, "name": v, "date": "", "body": "", "url": ""} for v in versions]


def _patched(current: str, releases: list[dict]):
    base = "media_preview_generator.web.routes.api_system"
    return (
        patch(
            "media_preview_generator.web.system_info.read_version_info",
            return_value={"current_version": current, "install_type": "docker"},
        ),
        patch(f"{base}._fetch_github_releases", return_value=releases),
    )


def _whats_new(client, headers: dict, current: str, releases: list[dict]) -> dict:
    version, fetch = _patched(current, releases)
    with version, fetch:
        return client.get("/api/system/whats-new", headers=headers).get_json()


class TestFirstVisit:
    """An install with no ``last_seen_version`` sees nothing, and only a comparable version is stored."""

    @pytest.fixture(autouse=True)
    def _no_baseline(self, client):
        _settings_manager().update({"last_seen_version": ""})

    @pytest.mark.parametrize(
        ("current", "stored"),
        [
            pytest.param("4.0.0", "4.0.0", id="release"),
            pytest.param("dev@abc1234", "4.0.0", id="dev-build"),
            pytest.param("PR-12", "4.0.0", id="pr-build"),
            pytest.param("local build", "", id="local-build"),
            pytest.param("0.0.0", "", id="unknown-version"),
        ],
    )
    def test_the_running_build_is_marked_seen(self, client, auth_headers, current, stored):
        body = _whats_new(client, auth_headers, current, _releases("4.0.0", "3.7.5"))

        assert body == {"has_new": False, "entries": []}
        assert (_settings_manager().get("last_seen_version") or "") == stored

    def test_a_dev_build_with_no_release_known_stores_nothing(self, client, auth_headers):
        body = _whats_new(client, auth_headers, "dev@abc1234", [])

        assert body["has_new"] is False
        assert not _settings_manager().get("last_seen_version")

    def test_the_next_dev_build_shows_no_past_release(self, client, auth_headers):
        releases = _releases("4.0.0", "3.7.5")
        _whats_new(client, auth_headers, "dev@aaaaaaa", releases)

        assert _whats_new(client, auth_headers, "dev@bbbbbbb", releases) == {"has_new": False, "entries": []}


def test_every_unseen_release_is_shown_however_many_there_are(client, auth_headers):
    _settings_manager().update({"last_seen_version": "1.0.0"})
    releases = _releases(*[f"2.{minor}.0" for minor in range(14)])

    body = _whats_new(client, auth_headers, "2.13.0", releases)

    assert [e["version"] for e in body["entries"]] == [e["version"] for e in releases]


class TestLiveReleaseFetch:
    """The GitHub fallback, used when the image has no bundled release notes."""

    @pytest.fixture(autouse=True)
    def _cold_without_bundle(self, tmp_path, monkeypatch):
        from media_preview_generator.web.routes import api_system

        monkeypatch.setattr(api_system, "_RELEASE_NOTES_BUNDLE", tmp_path / "missing.json")
        monkeypatch.setitem(api_system._RELEASES_CACHE, "result", None)
        monkeypatch.setitem(api_system._RELEASES_CACHE, "fetched_at", 0.0)
        monkeypatch.setitem(api_system._RELEASES_CACHE, "ttl", 0)

    @staticmethod
    def _github(monkeypatch, tags: list[str], calls: list[dict]):
        import requests

        class Resp:
            def raise_for_status(self):
                pass

            def json(self):
                return [{"tag_name": tag, "draft": False} for tag in tags]

        def get(url, **kwargs):
            calls.append(kwargs)
            return Resp()

        monkeypatch.setattr(requests, "get", get)

    @pytest.mark.parametrize("bundle_text", [None, "not json {{{"], ids=["missing", "unparseable"])
    def test_without_a_usable_bundle_github_is_asked_once_an_hour(self, tmp_path, monkeypatch, bundle_text):
        import requests

        from media_preview_generator.web.routes import api_system

        if bundle_text is not None:
            (tmp_path / "missing.json").write_text(bundle_text)
        release = {
            "tag_name": "v8.8.8",
            "name": "fallback",
            "published_at": "2030-01-01T00:00:00Z",
            "body": "from gh",
            "html_url": "https://example.test/v8.8.8",
            "draft": False,
        }
        calls: list[str] = []

        class Resp:
            def raise_for_status(self):
                pass

            def json(self):
                return [{**release, "tag_name": "v9.0.0", "draft": True}, release]

        def get(url, **kwargs):
            calls.append(url)
            return Resp()

        monkeypatch.setattr(requests, "get", get)
        expected = [
            {
                "version": "8.8.8",
                "name": "fallback",
                "date": "2030-01-01T00:00:00Z",
                "body": "from gh",
                "url": "https://example.test/v8.8.8",
            }
        ]

        assert api_system._fetch_github_releases() == expected
        assert api_system._fetch_github_releases() == expected
        assert len(calls) == 1

    def test_plugin_and_node_releases_do_not_use_up_places(self, monkeypatch):
        from media_preview_generator.web.routes import api_system

        calls: list[dict] = []
        others = [f"plugin-v10.11.1.{n}" for n in range(20)] + ["emby-plugin-v1.0.0", "marker-agent-v1.3.0"]
        self._github(monkeypatch, others + [f"5.{n}.0" for n in range(40)], calls)

        versions = [e["version"] for e in api_system._fetch_github_releases()]

        assert versions == [f"5.{n}.0" for n in range(30)]
        assert calls[0]["params"] == {"per_page": 100}

    def test_a_failed_fetch_is_not_repeated_on_the_next_load(self, monkeypatch):
        import requests

        from media_preview_generator.web.routes import api_system

        calls: list[str] = []

        def get(url, **kwargs):
            calls.append(url)
            raise requests.ConnectionError("unreachable")

        monkeypatch.setattr(requests, "get", get)

        assert api_system._fetch_github_releases() == []
        assert api_system._fetch_github_releases() == []
        assert len(calls) == 1

        api_system._RELEASES_CACHE["fetched_at"] -= api_system._RELEASES_FAILURE_TTL
        assert api_system._fetch_github_releases() == []
        assert len(calls) == 2

    def test_the_request_is_made_without_holding_the_cache_lock(self, monkeypatch):
        import requests

        from media_preview_generator.web.routes import api_system

        held: list[bool] = []

        def get(url, **kwargs):
            held.append(api_system._RELEASES_CACHE_LOCK.locked())
            raise requests.ConnectionError("unreachable")

        monkeypatch.setattr(requests, "get", get)

        api_system._fetch_github_releases()

        assert held == [False]
