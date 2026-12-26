"""Jellyfin's previews readiness: scheduled task, vendor generation and off-media trickplay."""

# ruff: noqa: F811 - imported fixtures

from __future__ import annotations

import os
from unittest.mock import MagicMock, patch

import pytest
import requests

from media_preview_generator.output import BifBundle, JellyfinTrickplayAdapter
from media_preview_generator.servers import (
    JellyfinServer,
    ServerConfig,
    ServerType,
)
from tests.helpers.jellyfin_server import (  # noqa: F401 - fixtures
    _SCAN_ON,
    _folder,
    _jelly_config,
    fake_jellyfin,
    jelly,
)
from tests.helpers.skips import posix_not_root


def _trickplay_task(*, triggers: int = 0, state: str = "Idle") -> dict:
    return {
        "Name": "Generate Trickplay Images",
        "Key": "RefreshTrickplayImages",
        "Id": "sched-trickplay-id",
        "Triggers": [{"Type": "DailyTrigger", "TimeOfDayTicks": 108_000_000_000}] * triggers,
        "State": state,
        "Description": "Creates trickplay previews for videos.",
    }


class TestPreviewsReadinessJellyfin:
    """Unified previews_readiness envelope — shape, overall_ok derivation,
    and per-check ``actions`` metadata (esp. destructive ``confirm``)."""

    @staticmethod
    def _readiness(jelly, fake_request) -> dict:
        with patch.object(JellyfinServer, "_request", side_effect=fake_request):
            return jelly.previews_readiness()

    @staticmethod
    def _section(payload: dict, section_id: str) -> dict:
        return next(s for s in payload["sections"] if s["id"] == section_id)

    def test_unified_envelope_shape(self, jelly, fake_jellyfin):
        payload = self._readiness(jelly, fake_jellyfin(tasks=[_trickplay_task()]))

        assert payload["vendor"] == "jellyfin"
        assert payload["overall_ok"] is True
        section_ids = [s["id"] for s in payload["sections"]]
        # Jellyfin emits: connection, version, plugin, library_settings,
        # server_options, vendor_extraction.
        assert "connection" in section_ids
        assert "version" in section_ids
        assert "plugin" in section_ids
        assert "library_settings" in section_ids
        assert "server_options" in section_ids
        assert "vendor_extraction" in section_ids

        # Every check has the canonical keys the frontend walks.
        for section in payload["sections"]:
            assert "id" in section
            assert "title" in section
            assert "ok" in section
            assert "checks" in section
            for check in section["checks"]:
                assert "id" in check
                assert "label" in check
                assert "tooltip" in check
                assert "ok" in check
                assert "severity" in check
                assert "actions" in check

    def test_destructive_flags_carry_confirm_payload(self, jelly, fake_jellyfin):
        """EnableTrickplayImageExtraction=false deletes published tiles.
        The disable action MUST carry a type-confirm blob with the exact
        phrase 'disable trickplay'. Removing the confirm from the code
        would let a click-through footgun into production."""
        # Healthy libraries have EnableTrickplayImageExtraction on, so the disable toggle renders.
        payload = self._readiness(jelly, fake_jellyfin())

        library_section = next(s for s in payload["sections"] if s["id"] == "library_settings")
        # Find the EnableTrickplayImageExtraction row.
        enable_tp_row = next(
            c for c in library_section["checks"] if c["meta"].get("flag") == "EnableTrickplayImageExtraction"
        )
        disable_action = enable_tp_row["actions"]["disable"]
        confirm = disable_action["confirm"]
        assert confirm is not None, (
            "disabling EnableTrickplayImageExtraction is DATA-DESTRUCTIVE "
            "(Jellyfin deletes published tiles) — MUST carry a confirm payload"
        )
        assert confirm["kind"] == "type"
        assert confirm["phrase"] == "disable trickplay"
        # Body must cite the deletion so users understand the risk.
        assert "DELETE" in confirm["body"] or "delete" in confirm["body"].lower()

    def test_plugin_uninstall_carries_confirm_payload(self, jelly, fake_jellyfin):
        """The 'Uninstall plugin' toggle needs a confirm — not type-to-confirm
        (not data-destructive), but a button confirm so an accidental
        click doesn't restart Jellyfin unexpectedly."""
        payload = self._readiness(jelly, fake_jellyfin())

        plugin_section = next(s for s in payload["sections"] if s["id"] == "plugin")
        row = plugin_section["checks"][0]
        disable = row["actions"]["disable"]
        assert disable["action"] == "uninstall_plugin"
        assert disable["confirm"] is not None
        assert disable["confirm"]["kind"] == "button"

    def test_plugin_absent_with_mode_a_library_is_critical(self, jelly, fake_jellyfin):
        """Plugin 404 + any library with ExtractTrickplayImagesDuringLibraryScan=false
        is a hard failure: without the plugin, nothing adopts our tiles and
        scrubbing previews never render. The row MUST be red (ok=False,
        severity=critical)."""
        payload = self._readiness(jelly, fake_jellyfin(plugin_version=None))

        plugin_section = next(s for s in payload["sections"] if s["id"] == "plugin")
        assert plugin_section["ok"] is False, (
            "plugin-absent + Mode A library must fail: the on-disk tiles sit invisible forever"
        )
        assert plugin_section["severity"] == "critical"
        row = plugin_section["checks"][0]
        assert row["ok"] is False
        assert row["severity"] == "critical"
        assert "Movies" in row["reason"]
        assert row["meta"]["plugin_required"] is True
        assert "Movies" in row["meta"]["mode_a_libraries"]
        # overall_ok must fall through — plugin is a real block now.
        assert payload["overall_ok"] is False

    def test_plugin_absent_with_all_mode_b_libraries_is_ok(self, jelly, fake_jellyfin):
        """Plugin 404 is fine when every library has scan-extraction enabled
        (Mode B — Jellyfin adopts tiles on its own next scan). The row
        stays a green tick with info severity."""
        payload = self._readiness(jelly, fake_jellyfin(plugin_version=None, folders=[_folder(_SCAN_ON)]))

        plugin_section = next(s for s in payload["sections"] if s["id"] == "plugin")
        assert plugin_section["ok"] is True
        assert plugin_section["severity"] == "info"
        row = plugin_section["checks"][0]
        assert row["ok"] is True
        assert row["meta"]["plugin_required"] is False

    def test_plugin_absent_with_no_libraries_is_ok(self, jelly, fake_jellyfin):
        """No libraries (a fresh install) means nothing depends on the plugin, so it is optional. An inverted
        plugin-required condition would show this user a red critical row."""
        payload = self._readiness(jelly, fake_jellyfin(plugin_version=None, folders=[]))

        plugin_section = next(s for s in payload["sections"] if s["id"] == "plugin")
        assert plugin_section["ok"] is True
        assert plugin_section["severity"] == "info"
        row = plugin_section["checks"][0]
        assert row["meta"]["plugin_required"] is False
        assert row["meta"]["mode_a_libraries"] == []

    @pytest.mark.parametrize("options", [None, _SCAN_ON], ids=["mode-a", "mode-b"])
    def test_plugin_installed_passes_in_either_library_mode(self, jelly, fake_jellyfin, options):
        payload = self._readiness(jelly, fake_jellyfin(folders=[_folder(options)]))

        plugin_section = self._section(payload, "plugin")
        assert plugin_section["ok"] is True
        assert plugin_section["severity"] == "info"
        assert plugin_section["checks"][0]["ok"] is True

    def test_vendor_extraction_probe_failure_is_not_green(self, jelly, fake_jellyfin):
        """A library list that can't be read is a failing row the page shows ("recommended"; it hides "info" ones)."""
        server = fake_jellyfin()

        def request(method, path, **kwargs):
            if path == "/Library/VirtualFolders":
                raise requests.ConnectionError("boom")
            return server(method, path, **kwargs)

        payload = self._readiness(jelly, request)

        vendor = next(s for s in payload["sections"] if s["id"] == "vendor_extraction")
        assert (vendor["ok"], vendor["severity"]) == (False, "recommended")
        row = vendor["checks"][0]
        assert (row["ok"], row["severity"]) == (False, "recommended")
        assert "boom" in (row["reason"] or "")
        assert row["current"] == "unknown (probe failed)"
        assert row["actions"] == {}

    @staticmethod
    def _non_video_folders(options: dict) -> list[dict]:
        kinds = ["music", "musicvideos", "photos", "books", "audiobooks", "boxsets"]
        return [_folder(options, name=kind.title(), item_id=kind, kind=kind) for kind in kinds]

    def test_skips_non_video_collection_types(self, jelly, fake_jellyfin):
        """Music, photo, book and Collections folders have no trickplay flags: a row for them would tell the user
        to change settings Jellyfin doesn't offer for those types."""
        bad_options = {
            "EnableTrickplayImageExtraction": False,
            "SaveTrickplayWithMedia": False,
            "ExtractTrickplayImagesDuringLibraryScan": True,
            "EnableRealtimeMonitor": False,
        }
        folders = [_folder(kind="movies"), *self._non_video_folders(bad_options)]

        payload = self._readiness(jelly, fake_jellyfin(folders=folders, tasks=[_trickplay_task()]))

        library_ids = {
            check["meta"]["library_id"]
            for section in payload["sections"]
            for check in section.get("checks", [])
            if check.get("meta", {}).get("library_id") is not None
        }
        assert library_ids == {"m"}

    def test_non_video_libraries_never_make_the_plugin_required(self, jelly, fake_jellyfin):
        """Scan-time extraction off means "Mode A" only for a library that holds video."""
        folders = [_folder(_SCAN_ON, kind="movies"), *self._non_video_folders({})]

        payload = self._readiness(jelly, fake_jellyfin(plugin_version=None, folders=folders))

        row = self._section(payload, "plugin")["checks"][0]
        assert row["meta"]["plugin_required"] is False
        assert row["meta"]["mode_a_libraries"] == []
        assert row["ok"] is True

    def test_check_settings_health_skips_non_video_collection_types(self, jelly):
        """The legacy ``check_settings_health`` must also skip non-video
        libraries — same reason as ``previews_readiness``.
        """
        folders = [
            {
                "Name": "Movies",
                "ItemId": "m",
                "CollectionType": "movies",
                "LibraryOptions": {
                    "EnableTrickplayImageExtraction": True,
                    "SaveTrickplayWithMedia": True,
                    "ExtractTrickplayImagesDuringLibraryScan": False,
                    "EnableRealtimeMonitor": True,
                },
            },
            {
                "Name": "Music",
                "ItemId": "music",
                "CollectionType": "music",
                "LibraryOptions": {
                    "EnableTrickplayImageExtraction": False,
                    "SaveTrickplayWithMedia": False,
                    "ExtractTrickplayImagesDuringLibraryScan": True,
                    "EnableRealtimeMonitor": False,
                },
            },
        ]
        jelly._media_preview_bridge_installed = True
        with patch.object(JellyfinServer, "_request") as req:
            req.return_value = MagicMock(
                json=MagicMock(return_value=folders),
                raise_for_status=MagicMock(),
            )
            issues = jelly.check_settings_health()
        # Movies row is clean → no issues. Music row is filtered out
        # before per-flag evaluation → zero issues total.
        assert issues == [], f"check_settings_health must not surface issues for music libraries; got {issues}"


class TestScheduledTrickplayState:
    """The readiness card reads every key of the answer, so each way the probe can come up empty returns them all."""

    NOT_FOUND = {"found": False, "task_id": "", "triggers_count": 0, "state": "", "description": ""}

    @pytest.mark.parametrize(
        ("answer", "error"),
        [
            pytest.param(requests.ConnectionError("refused"), "ConnectionError: refused", id="no-answer"),
            pytest.param(MagicMock(status_code=404), "HTTP 404", id="http-error"),
            pytest.param(
                MagicMock(status_code=200, json=MagicMock(side_effect=ValueError("cut off"))),
                "bad JSON: cut off",
                id="bad-json",
            ),
            pytest.param(
                MagicMock(status_code=200, json=MagicMock(return_value={"Items": []})),
                "unexpected /ScheduledTasks shape",
                id="not-a-list",
            ),
            pytest.param(
                MagicMock(status_code=200, json=MagicMock(return_value=[{"Key": "Another"}])), "", id="no-such-task"
            ),
        ],
    )
    def test_an_empty_probe_says_why(self, answer, error):
        config = ServerConfig(id="j", type=ServerType.JELLYFIN, name="J", enabled=True, url="http://jf:8096", auth={})
        server = JellyfinServer(config)
        with patch.object(JellyfinServer, "_request", side_effect=[answer]):
            assert server.get_scheduled_trickplay_state() == {**self.NOT_FOUND, "error": error}


class TestScheduledTrickplayTaskReadiness:
    """The scheduled "Generate Trickplay Images" task: its advice flips on the plugin.

      * Plugin installed (Mode A): the daily task duplicates work, so disabling is recommended.
      * No plugin (Mode B): the daily task is the only registration path, so disabled is critical.

    Each test pins severity, current/recommended copy and the action shape.
    """

    @staticmethod
    def _wire(fake_jellyfin, *, plugin_installed: bool, triggers_count: int):
        """The libraries are in the mode that suits the plugin state, so only the task row can fail the card."""
        return fake_jellyfin(
            plugin_version="10.11.0.2" if plugin_installed else None,
            folders=[_folder(None if plugin_installed else _SCAN_ON)],
            tasks=[_trickplay_task(triggers=triggers_count)],
        )

    def test_mode_a_with_triggers_recommends_disable(self, jelly, fake_jellyfin):
        """Plugin installed + task armed → Recommended severity, disable button present."""
        with patch.object(
            JellyfinServer, "_request", side_effect=self._wire(fake_jellyfin, plugin_installed=True, triggers_count=1)
        ):
            payload = jelly.previews_readiness()

        sched = next(s for s in payload["sections"] if s["id"] == "scheduled_trickplay")
        assert sched["severity"] == "recommended", sched
        assert sched["ok"] is False
        check = sched["checks"][0]
        # The disable action MUST exist and carry the right body — a
        # bug-blind ``"disable" in actions`` would pass if a future
        # refactor renamed the args key. Pin the args shape.
        assert check["actions"]["disable"]["action"] == "set_scheduled_trickplay"
        assert check["actions"]["disable"]["args"] == {"enabled": False}
        # Mode A row's recommended copy must mention the plugin so users
        # understand why disabling is safe for them specifically.
        assert "Bridge plugin" in (check["recommended"] or "")
        # The explicit fix_action hint MUST point at "disable" so the
        # JS direction-picker picks the right action key. The truthy
        # string ``recommended`` would otherwise trigger the boolean
        # fallback at the JS side and pick "enable" — silently doing
        # the OPPOSITE of the row's recommendation. Pin the contract
        # so a regression that drops the hint fails this test.
        assert check["fix_action"] == "disable", (
            f"Mode A + armed row must declare fix_action='disable'; got {check.get('fix_action')!r}"
        )

    def test_mode_a_without_triggers_is_all_good(self, jelly, fake_jellyfin):
        """Plugin installed + task disabled → info severity, ok=True."""
        with patch.object(
            JellyfinServer, "_request", side_effect=self._wire(fake_jellyfin, plugin_installed=True, triggers_count=0)
        ):
            payload = jelly.previews_readiness()

        sched = next(s for s in payload["sections"] if s["id"] == "scheduled_trickplay")
        assert sched["severity"] == "info"
        assert sched["ok"] is True
        check = sched["checks"][0]
        # No disable button (already disabled) but enable available
        # for users who plan to uninstall the plugin.
        assert "disable" not in check["actions"]
        assert "enable" in check["actions"]

    def test_mode_b_with_triggers_is_informational(self, jelly, fake_jellyfin):
        """No plugin + task armed → info severity, NO actions (don't
        offer disable because it would break registration)."""
        with patch.object(
            JellyfinServer, "_request", side_effect=self._wire(fake_jellyfin, plugin_installed=False, triggers_count=1)
        ):
            payload = jelly.previews_readiness()

        sched = next(s for s in payload["sections"] if s["id"] == "scheduled_trickplay")
        check = sched["checks"][0]
        assert check["severity"] == "info"
        assert check["ok"] is True
        # CRITICAL: no disable action when plugin is missing — disabling
        # the task in Mode B silently breaks trickplay registration.
        # If this assertion ever fires, the UI has a footgun.
        assert "disable" not in check["actions"], (
            "Mode B (no plugin) MUST NOT offer a disable action — the task is "
            "the only registration path. UI would let users silently break "
            "their trickplay setup."
        )
        assert payload["overall_ok"] is True

    def test_mode_b_without_triggers_is_critical(self, jelly, fake_jellyfin):
        """No plugin + task disabled → critical: trickplay broken silently."""
        with patch.object(
            JellyfinServer, "_request", side_effect=self._wire(fake_jellyfin, plugin_installed=False, triggers_count=0)
        ):
            payload = jelly.previews_readiness()

        sched = next(s for s in payload["sections"] if s["id"] == "scheduled_trickplay")
        check = sched["checks"][0]
        assert check["severity"] == "critical", check
        assert check["ok"] is False
        # The enable action must be present so the user can fix this.
        assert check["actions"]["enable"]["args"] == {"enabled": True}
        # Explicit fix_action hint = re-enable (Mode B + no triggers).
        assert check["fix_action"] == "enable", (
            f"Mode B + disabled row must declare fix_action='enable'; got {check.get('fix_action')!r}"
        )
        assert payload["overall_ok"] is False, (
            "Critical-severity scheduled-task row must trip overall_ok so the badge surfaces the breakage."
        )


class TestVendorExtractionAgreesWithPluginRule:
    """The "Vendor-side preview generation" row must agree with the per-library rule.

    ``_recommended_settings`` makes scan-time extraction plugin-aware: OFF when
    the Media Preview Bridge plugin registers our tiles, ON when it doesn't
    (Jellyfin's scan is then how our tiles get adopted). The vendor row used
    to recommend "stopped" unconditionally and offer a Disable that switched
    scan-time extraction off even without the plugin — so previews never got
    adopted. Matrix: plugin present × absent, scan-time extraction on × off.
    """

    MATRIX = [
        pytest.param(True, True, id="plugin-scan_on"),
        pytest.param(True, False, id="plugin-scan_off"),
        pytest.param(False, True, id="no_plugin-scan_on"),
        pytest.param(False, False, id="no_plugin-scan_off"),
    ]

    @staticmethod
    def _wire(fake_jellyfin, *, plugin_installed: bool, scan_on: bool, posts: list[dict] | None = None):
        return fake_jellyfin(
            plugin_version="10.11.0.2" if plugin_installed else None,
            folders=[_folder({"ExtractTrickplayImagesDuringLibraryScan": scan_on})],
            posts=posts,
        )

    def _rows(self, jelly, fake_jellyfin, *, plugin_installed: bool, scan_on: bool) -> tuple[dict, dict]:
        """Return (library scan-extraction row, vendor-extraction row)."""
        with patch.object(
            JellyfinServer,
            "_request",
            side_effect=self._wire(fake_jellyfin, plugin_installed=plugin_installed, scan_on=scan_on),
        ):
            payload = jelly.previews_readiness()
        library = next(s for s in payload["sections"] if s["id"] == "library_settings")
        library_row = next(
            c for c in library["checks"] if c["meta"].get("flag") == "ExtractTrickplayImagesDuringLibraryScan"
        )
        vendor = next(s for s in payload["sections"] if s["id"] == "vendor_extraction")
        return library_row, vendor["checks"][0]

    @pytest.mark.parametrize(("plugin_installed", "scan_on"), MATRIX)
    def test_library_row_recommends_scan_extraction_only_when_plugin_absent(
        self, jelly, fake_jellyfin, plugin_installed: bool, scan_on: bool
    ) -> None:
        library_row, _ = self._rows(jelly, fake_jellyfin, plugin_installed=plugin_installed, scan_on=scan_on)

        assert library_row["recommended"] is (not plugin_installed)
        assert library_row["current"] is scan_on
        assert library_row["ok"] is (scan_on is not plugin_installed)
        assert library_row["severity"] == ("recommended" if plugin_installed else "critical")

    @pytest.mark.parametrize(("plugin_installed", "scan_on"), MATRIX)
    def test_vendor_row_fix_matches_library_row_when_readiness_probed(
        self, jelly, fake_jellyfin, plugin_installed: bool, scan_on: bool
    ) -> None:
        library_row, vendor_row = self._rows(jelly, fake_jellyfin, plugin_installed=plugin_installed, scan_on=scan_on)

        fix_key = vendor_row.get("fix_action")
        assert fix_key in vendor_row["actions"], f"vendor row names no usable fix action: {fix_key!r}"
        fix = vendor_row["actions"][fix_key]
        assert fix["action"] == "set_vendor_extraction"
        assert fix["args"]["scan_extraction"] is library_row["recommended"], (
            "vendor row's fix contradicts the per-library scan-extraction recommendation"
        )
        assert vendor_row["recommended"].startswith("stopped" if plugin_installed else "running")

    @pytest.mark.parametrize(("plugin_installed", "scan_on"), MATRIX)
    def test_vendor_row_offers_disable_only_when_plugin_installed(
        self, jelly, fake_jellyfin, plugin_installed: bool, scan_on: bool
    ) -> None:
        _, vendor_row = self._rows(jelly, fake_jellyfin, plugin_installed=plugin_installed, scan_on=scan_on)

        disables = [a for a in vendor_row["actions"].values() if a["args"].get("scan_extraction") is False]
        assert bool(disables) is plugin_installed

    @pytest.mark.parametrize(("plugin_installed", "scan_on"), MATRIX)
    def test_vendor_fix_action_writes_library_row_recommendation_when_applied(
        self, jelly, fake_jellyfin, plugin_installed: bool, scan_on: bool
    ) -> None:
        library_row, vendor_row = self._rows(jelly, fake_jellyfin, plugin_installed=plugin_installed, scan_on=scan_on)
        fix = vendor_row["actions"][vendor_row["fix_action"]]
        posts: list[dict] = []

        with patch.object(
            JellyfinServer,
            "_request",
            side_effect=self._wire(fake_jellyfin, plugin_installed=plugin_installed, scan_on=scan_on, posts=posts),
        ):
            results = jelly.set_vendor_extraction(**fix["args"])

        assert results == {"m": "ok"}
        assert len(posts) == 1
        written = posts[0]["LibraryOptions"]
        assert written["ExtractTrickplayImagesDuringLibraryScan"] is library_row["recommended"]
        assert written["EnableTrickplayImageExtraction"] is True
        assert written["SaveTrickplayWithMedia"] is True


class TestOffMediaServerConfig:
    """Off-media (`output.save_with_media=false`) reshapes the Jellyfin
    server's recommended settings, vendor-extraction writes, plugin
    requirement, and adds a config-dir RW-mount readiness check."""

    def test_recommended_save_trickplay_with_media_true_by_default(self):
        jelly = JellyfinServer(_jelly_config())
        rec = {flag: want for flag, _label, want, _sev, _why in jelly._recommended_settings()}
        assert rec["SaveTrickplayWithMedia"] is True

    def test_recommended_save_trickplay_with_media_flips_false_off_media(self):
        jelly = JellyfinServer(_jelly_config(output={"save_with_media": False}))
        rows = {flag: (want, sev) for flag, _label, want, sev, _why in jelly._recommended_settings()}
        # Off-media: Jellyfin must read from <config>/data/trickplay (where the
        # app writes), so the recommended value is the inverse of the default.
        assert rows["SaveTrickplayWithMedia"][0] is False
        assert rows["SaveTrickplayWithMedia"][1] == "critical"

    def test_vendor_status_counts_off_media_library_as_stopped(self):
        jelly = JellyfinServer(_jelly_config(output={"save_with_media": False}))
        folders = [
            {
                "Name": "Movies",
                "ItemId": "m",
                "CollectionType": "movies",
                "LibraryOptions": {
                    "ExtractTrickplayImagesDuringLibraryScan": False,
                    "SaveTrickplayWithMedia": False,  # off-media recommended state
                },
            }
        ]
        with patch.object(
            JellyfinServer,
            "_request",
            return_value=MagicMock(status_code=200, json=MagicMock(return_value=folders), raise_for_status=MagicMock()),
        ):
            status = jelly.get_vendor_extraction_status()
        assert status["stopped_count"] == 1
        assert status["extracting_count"] == 0

    def test_set_vendor_extraction_writes_save_false_when_off_media(self):
        jelly = JellyfinServer(_jelly_config(output={"save_with_media": False}))
        folders = [{"Name": "Movies", "ItemId": "m", "CollectionType": "movies", "LibraryOptions": {}}]
        sent = {}

        def fake_request(method, url, **kwargs):
            if url == "/Library/VirtualFolders" and method == "GET":
                return MagicMock(status_code=200, json=MagicMock(return_value=folders), raise_for_status=MagicMock())
            if url == "/Library/VirtualFolders/LibraryOptions":
                sent.update(kwargs["json_body"]["LibraryOptions"])
                return MagicMock(status_code=204, raise_for_status=MagicMock())
            raise AssertionError(f"unexpected {method} {url}")

        with patch.object(JellyfinServer, "_request", side_effect=fake_request):
            jelly.set_vendor_extraction(scan_extraction=False)
        assert sent["SaveTrickplayWithMedia"] is False
        assert sent["EnableTrickplayImageExtraction"] is True

    def test_set_vendor_extraction_writes_save_true_media_adjacent(self):
        jelly = JellyfinServer(_jelly_config())  # default media-adjacent
        folders = [{"Name": "Movies", "ItemId": "m", "CollectionType": "movies", "LibraryOptions": {}}]
        sent = {}

        def fake_request(method, url, **kwargs):
            if url == "/Library/VirtualFolders" and method == "GET":
                return MagicMock(status_code=200, json=MagicMock(return_value=folders), raise_for_status=MagicMock())
            if url == "/Library/VirtualFolders/LibraryOptions":
                sent.update(kwargs["json_body"]["LibraryOptions"])
                return MagicMock(status_code=204, raise_for_status=MagicMock())
            raise AssertionError(f"unexpected {method} {url}")

        with patch.object(JellyfinServer, "_request", side_effect=fake_request):
            jelly.set_vendor_extraction(scan_extraction=False)
        assert sent["SaveTrickplayWithMedia"] is True

    def test_set_vendor_extraction_leaves_save_with_media_alone_when_jellyfin_generates(self):
        """Handing generation back to Jellyfin keeps whatever the user set, even against the off-media default."""
        jelly = JellyfinServer(_jelly_config(output={"save_with_media": False}))
        folders = [_folder({"SaveTrickplayWithMedia": True})]
        sent = {}

        def fake_request(method, url, **kwargs):
            if method == "POST":
                sent.update(kwargs["json_body"]["LibraryOptions"])
            return MagicMock(status_code=200, json=MagicMock(return_value=folders), raise_for_status=MagicMock())

        with patch.object(JellyfinServer, "_request", side_effect=fake_request):
            jelly.set_vendor_extraction(scan_extraction=True)
        assert sent["ExtractTrickplayImagesDuringLibraryScan"] is True
        assert sent["SaveTrickplayWithMedia"] is True

    def test_check_plugin_installed_caches_trickplay_root(self):
        jelly = JellyfinServer(_jelly_config())
        resp = MagicMock(
            status_code=200,
            json=MagicMock(return_value={"ok": True, "version": "10.11.0.3", "trickplayRoot": "data/trickplay"}),
        )
        with patch.object(JellyfinServer, "_request", return_value=resp):
            jelly.check_plugin_installed()
        assert jelly.offmedia_trickplay_root == "data/trickplay"

    def test_offmedia_trickplay_root_none_when_absent(self):
        jelly = JellyfinServer(_jelly_config())
        resp = MagicMock(status_code=200, json=MagicMock(return_value={"ok": True, "version": "10.11.0.2"}))
        with patch.object(JellyfinServer, "_request", return_value=resp):
            jelly.check_plugin_installed()
        assert jelly.offmedia_trickplay_root is None


class TestRefusedTrickplayRoot:
    """A trickplay folder outside Jellyfin's config folder is refused, never swapped for the default."""

    def test_the_publisher_refuses_it_and_setup_health_says_so(self, tmp_path, fake_jellyfin):
        cfg_dir = tmp_path / "jellyfin-config"
        (cfg_dir / "data").mkdir(parents=True)
        output = {"save_with_media": False, "jellyfin_config_folder": str(cfg_dir)}
        jelly = JellyfinServer(_jelly_config(output=output))
        answers = fake_jellyfin(
            plugin_version="10.11.0.3",
            trickplay_root="../elsewhere",
            folders=[_folder({"SaveTrickplayWithMedia": False}, kind="movies")],
        )
        bundle = BifBundle.for_lookup("/m/Foo.mkv")
        adapter = JellyfinTrickplayAdapter(save_with_media=False, jellyfin_config_folder=str(cfg_dir))

        with patch.object(JellyfinServer, "_request", side_effect=answers):
            payload = jelly.previews_readiness()
            with pytest.raises(ValueError, match="trickplay folder"):
                adapter.compute_output_paths(bundle, jelly, "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d")

        [check] = [c for s in payload["sections"] for c in s["checks"] if c["id"] == "config_folder_writable"]
        assert (check["ok"], check["severity"], check["current"]) == (False, "critical", "wrong trickplay folder")
        assert "'../elsewhere'" in check["reason"]


class TestOffMediaReadiness:
    """Off-media adds a config-dir RW-mount readiness section and makes the
    plugin a hard requirement."""

    @pytest.fixture
    def wire(self, fake_jellyfin):
        def build(*, plugin_ok: bool = True, options: dict | None = None):
            return fake_jellyfin(
                plugin_version="10.11.0.3" if plugin_ok else None,
                trickplay_root="data/trickplay",
                folders=[_folder({"SaveTrickplayWithMedia": False, **(options or {})}, kind="movies")],
            )

        return build

    def _find_check(self, payload, check_id):
        for section in payload["sections"]:
            for check in section["checks"]:
                if check["id"] == check_id:
                    return section, check
        return None, None

    def test_config_folder_writable_section_present_and_ok(self, tmp_path, wire):
        cfg_dir = tmp_path / "jellyfin-config"
        cfg_dir.mkdir()
        (cfg_dir / "data").mkdir()  # the data/ marker — a real Jellyfin config dir
        jelly = JellyfinServer(_jelly_config(output={"save_with_media": False, "jellyfin_config_folder": str(cfg_dir)}))
        with patch.object(JellyfinServer, "_request", side_effect=wire()):
            payload = jelly.previews_readiness()
        _section, check = self._find_check(payload, "config_folder_writable")
        assert check is not None
        assert check["ok"] is True
        assert check["current"] == "writable"

    def test_config_folder_wrong_folder_is_critical(self, tmp_path, wire):
        """Exists + writable but NOT a Jellyfin config dir (no data/, plugins/,
        config/) — e.g. the user pointed it at a media folder or one level too
        deep. Must be caught as critical, mirroring Plex's Media/localhost
        check, instead of silently writing tiles Jellyfin will never read."""
        wrong = tmp_path / "some-media-folder"
        wrong.mkdir()
        (wrong / "Movie.mkv").write_bytes(b"\x00")  # looks like a media dir, not a config dir
        jelly = JellyfinServer(_jelly_config(output={"save_with_media": False, "jellyfin_config_folder": str(wrong)}))
        with patch.object(JellyfinServer, "_request", side_effect=wire()):
            payload = jelly.previews_readiness()
        section, check = self._find_check(payload, "config_folder_writable")
        assert check is not None
        assert check["ok"] is False
        assert check["current"] == "wrong folder"
        assert section["severity"] == "critical"
        assert "doesn't look like" in (check["reason"] or "")

    def test_config_folder_valid_when_only_plugins_marker_present(self, tmp_path, wire):
        """The marker set is lenient — any of data/ | plugins/ | config/ counts,
        so an unusual-but-valid Jellyfin layout isn't falsely flagged."""
        cfg_dir = tmp_path / "jf-cfg-plugins"
        cfg_dir.mkdir()
        (cfg_dir / "plugins").mkdir()  # no data/ yet, but plugins/ proves it's Jellyfin's config
        jelly = JellyfinServer(_jelly_config(output={"save_with_media": False, "jellyfin_config_folder": str(cfg_dir)}))
        with patch.object(JellyfinServer, "_request", side_effect=wire()):
            payload = jelly.previews_readiness()
        _section, check = self._find_check(payload, "config_folder_writable")
        assert check["ok"] is True
        assert check["current"] == "writable"

    def test_config_folder_missing_is_critical(self, tmp_path, wire):
        missing = tmp_path / "does-not-exist"
        jelly = JellyfinServer(_jelly_config(output={"save_with_media": False, "jellyfin_config_folder": str(missing)}))
        with patch.object(JellyfinServer, "_request", side_effect=wire()):
            payload = jelly.previews_readiness()
        section, check = self._find_check(payload, "config_folder_writable")
        assert check is not None
        assert check["ok"] is False
        assert section["severity"] == "critical"

    def test_no_config_folder_section_when_media_adjacent(self, tmp_path, wire):
        jelly = JellyfinServer(_jelly_config())  # default media-adjacent
        with patch.object(JellyfinServer, "_request", side_effect=wire()):
            payload = jelly.previews_readiness()
        _section, check = self._find_check(payload, "config_folder_writable")
        assert check is None

    @posix_not_root
    def test_config_folder_read_only_mount_is_critical(self, tmp_path, wire):
        """A :ro Docker mount is the most common real failure for this feature —
        the probe must catch it as read-only/critical without a test write."""
        cfg_dir = tmp_path / "jellyfin-config-ro"
        cfg_dir.mkdir()
        os.chmod(cfg_dir, 0o555)  # readable + executable, NOT writable
        try:
            jelly = JellyfinServer(
                _jelly_config(output={"save_with_media": False, "jellyfin_config_folder": str(cfg_dir)})
            )
            with patch.object(JellyfinServer, "_request", side_effect=wire()):
                payload = jelly.previews_readiness()
        finally:
            os.chmod(cfg_dir, 0o755)  # restore so tmp cleanup can remove it
        section, check = self._find_check(payload, "config_folder_writable")
        assert check is not None
        assert check["ok"] is False
        assert check["current"] == "read-only"
        assert section["severity"] == "critical"

    def test_config_folder_unset_is_critical(self, tmp_path, wire):
        """Off-media on but no config folder configured is an incomplete setup —
        surface it as critical so Setup Health guides the user to set it."""
        jelly = JellyfinServer(_jelly_config(output={"save_with_media": False}))
        with patch.object(JellyfinServer, "_request", side_effect=wire()):
            payload = jelly.previews_readiness()
        section, check = self._find_check(payload, "config_folder_writable")
        assert check is not None
        assert check["ok"] is False
        assert check["current"] == "unset"
        assert section["severity"] == "critical"

    def test_plugin_required_when_off_media(self, tmp_path, wire):
        """With scan-time extraction on, being off-media is the only thing that can require the plugin."""
        cfg_dir = tmp_path / "jellyfin-config"
        cfg_dir.mkdir()
        jelly = JellyfinServer(_jelly_config(output={"save_with_media": False, "jellyfin_config_folder": str(cfg_dir)}))
        with patch.object(JellyfinServer, "_request", side_effect=wire(plugin_ok=False, options=_SCAN_ON)):
            payload = jelly.previews_readiness()
        _section, check = self._find_check(payload, "plugin_installed")
        assert check["ok"] is False
        assert check["severity"] == "critical"
        assert check["meta"]["plugin_required"] is True
        assert check["meta"]["mode_a_libraries"] == []
        assert "Jellyfin's data folder" in check["reason"]
