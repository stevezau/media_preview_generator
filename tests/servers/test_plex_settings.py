"""Plex's preview settings: the health check, readiness and every write to them."""

# ruff: noqa: F811 - imported fixtures

from __future__ import annotations

from unittest.mock import MagicMock, call, patch

import pytest
import requests

from media_preview_generator.servers import (
    ConnectionResult,
    Library,
    PlexServer,
    plex_scheduled_jobs,
)
from tests.conftest import plex_server_config
from tests.helpers.plex_puts import record_pref_writes
from tests.helpers.plex_wrapper import plex_server_under_test, plex_wrapper  # noqa: F401 - fixtures


def _prefs_response(**values):
    """A MagicMock shaped like Plex's answer to ``GET /:/prefs``."""
    settings = [{"id": k, "value": v} for k, v in values.items()]
    return MagicMock(
        status_code=200,
        json=MagicMock(return_value={"MediaContainer": {"Setting": settings}}),
        raise_for_status=MagicMock(),
    )


class TestPlexSettingsHealth:
    """Plex's settings health check audits server-wide preferences via /:/prefs."""

    def test_no_issues_when_all_recommended(self, plex_wrapper):
        with patch("media_preview_generator.servers.plex_connection.requests.get") as get:
            get.return_value = _prefs_response(
                FSEventLibraryUpdatesEnabled=True,
                FSEventLibraryPartialScanEnabled=True,
                ScheduledLibraryUpdatesEnabled=True,
            )
            assert plex_wrapper.check_settings_health() == []

    def test_reports_each_misset_pref_as_server_wide(self, plex_wrapper):
        with patch("media_preview_generator.servers.plex_connection.requests.get") as get:
            get.return_value = _prefs_response(
                FSEventLibraryUpdatesEnabled=False,  # recommended
                FSEventLibraryPartialScanEnabled=False,  # recommended
                ScheduledLibraryUpdatesEnabled=False,  # recommended
            )
            issues = plex_wrapper.check_settings_health()
        assert len(issues) == 3
        # Server-wide prefs use library_id=None so the UI groups them apart.
        assert all(i.library_id is None and i.library_name == "" for i in issues)
        # All three are only "recommended": autopulse or Tdarr setups drive scans themselves (#237), so an off
        # auto-scan switch must not fail overall_ok.
        assert all(i.severity == "recommended" for i in issues)
        assert {i.flag for i in issues} == {
            "FSEventLibraryUpdatesEnabled",
            "FSEventLibraryPartialScanEnabled",
            "ScheduledLibraryUpdatesEnabled",
        }

    def test_a_failed_read_raises_instead_of_answering_all_good(self, plex_wrapper):
        with patch(
            "media_preview_generator.servers.plex_connection.requests.get",
            side_effect=requests.ConnectionError("offline"),
        ):
            with pytest.raises(requests.ConnectionError):
                plex_wrapper.check_settings_health()

    def test_text_values_count_as_the_booleans_they_spell(self, plex_wrapper):
        with patch("media_preview_generator.servers.plex_connection.requests.get") as get:
            get.return_value = _prefs_response(
                FSEventLibraryUpdatesEnabled="1",
                FSEventLibraryPartialScanEnabled="true",
                ScheduledLibraryUpdatesEnabled="0",
            )
            issues = plex_wrapper.check_settings_health()

        assert [i.flag for i in issues] == ["ScheduledLibraryUpdatesEnabled"]


class TestPlexApplyRecommended:
    """One PUT per misset Plex pref; results keyed `:<flag>` (server-wide)."""

    def test_writes_only_misset_prefs(self, plex_wrapper):
        # Two prefs are wrong; one is already correct. Apply must skip
        # the correct one (no PUT for it, no entry in results).
        with (
            patch("media_preview_generator.servers.plex_connection.requests.get") as get,
            patch("media_preview_generator.servers.plex_connection.requests.put") as put,
        ):
            get.return_value = _prefs_response(
                FSEventLibraryUpdatesEnabled=False,  # wrong
                FSEventLibraryPartialScanEnabled=True,  # correct
                ScheduledLibraryUpdatesEnabled=False,  # wrong
            )
            put.return_value = MagicMock(raise_for_status=MagicMock())

            results = plex_wrapper.apply_recommended_settings()

        # Exactly the two wrong prefs got results; the correct one didn't.
        assert set(results.keys()) == {
            ":FSEventLibraryUpdatesEnabled",
            ":ScheduledLibraryUpdatesEnabled",
        }
        assert all(v == "ok" for v in results.values())
        # Two PUT calls — one per flipped pref. Each carries the flag
        # name as a query param with value "true".
        assert put.call_count == 2
        flipped = {list(c.kwargs["params"].keys())[0]: list(c.kwargs["params"].values())[0] for c in put.call_args_list}
        assert flipped == {
            "FSEventLibraryUpdatesEnabled": "true",
            "ScheduledLibraryUpdatesEnabled": "true",
        }

    def test_flag_filter_restricts_target(self, plex_wrapper):
        # Caller asks for FSEvent only — even though Scheduled is also
        # wrong, leave it alone (no PUT for it).
        with (
            patch("media_preview_generator.servers.plex_connection.requests.get") as get,
            patch("media_preview_generator.servers.plex_connection.requests.put") as put,
        ):
            get.return_value = _prefs_response(
                FSEventLibraryUpdatesEnabled=False,
                FSEventLibraryPartialScanEnabled=False,
                ScheduledLibraryUpdatesEnabled=False,
            )
            put.return_value = MagicMock(raise_for_status=MagicMock())

            results = plex_wrapper.apply_recommended_settings(flags=["FSEventLibraryUpdatesEnabled"])

        assert set(results.keys()) == {":FSEventLibraryUpdatesEnabled"}
        assert put.call_count == 1
        assert list(put.call_args.kwargs["params"].keys()) == ["FSEventLibraryUpdatesEnabled"]


_TOKEN_IN_ERROR = "(401) http://plex:32400/:/prefs?X-Plex-Token=secret-token"


_APPLY_CALLS = {
    "recommended": lambda server: server.apply_recommended_settings(),
    "flag-values": lambda server: server.apply_flag_values(
        [
            {"flag": "FSEventLibraryUpdatesEnabled", "value": True},
            {"flag": "ScheduledLibraryUpdatesEnabled", "value": True},
        ]
    ),
}


class TestPlexApplyFailures:
    """What Apply answers when Plex's settings can't be read or written."""

    def test_a_failed_settings_read_is_reported_without_the_token(self, plex_wrapper):
        with patch(
            "media_preview_generator.servers.plex_connection.requests.get",
            side_effect=requests.ConnectionError(_TOKEN_IN_ERROR),
        ):
            results = plex_wrapper.apply_recommended_settings()

        assert results == {"_global": "failed to fetch preferences: (401) http://plex:32400/:/prefs?X-Plex-Token=****"}

    @pytest.mark.parametrize("apply", _APPLY_CALLS.values(), ids=_APPLY_CALLS)
    def test_one_failed_write_does_not_hide_the_other(self, plex_wrapper, apply):
        def put(url, **kwargs):
            if "FSEventLibraryUpdatesEnabled" in kwargs["params"]:
                raise requests.ConnectionError(_TOKEN_IN_ERROR)
            return MagicMock()

        with (
            patch(
                "media_preview_generator.servers.plex_connection.requests.get",
                return_value=_prefs_response(
                    FSEventLibraryUpdatesEnabled=False,
                    FSEventLibraryPartialScanEnabled=True,
                    ScheduledLibraryUpdatesEnabled=False,
                ),
            ),
            patch("media_preview_generator.servers.plex_connection.requests.put", side_effect=put),
        ):
            results = apply(plex_wrapper)

        assert results == {
            ":FSEventLibraryUpdatesEnabled": "error: (401) http://plex:32400/:/prefs?X-Plex-Token=****",
            ":ScheduledLibraryUpdatesEnabled": "ok",
        }

    @pytest.mark.parametrize("apply", _APPLY_CALLS.values(), ids=_APPLY_CALLS)
    def test_without_credentials_nothing_is_sent(self, mock_config, apply):
        mock_config.plex_token = ""
        server = PlexServer(plex_server_config(mock_config))
        with (
            patch("media_preview_generator.servers.plex_connection.requests.get") as get,
            patch("media_preview_generator.servers.plex_connection.requests.put") as put,
        ):
            results = apply(server)

        assert results == {"_global": "Enter the Plex URL and token."}
        get.assert_not_called()
        put.assert_not_called()


class TestPlexApplyFlagValues:
    """apply_flag_values: explicit per-flag value setting for Plex prefs."""

    def test_flips_flag_to_explicit_false(self, plex_wrapper):
        """Disable toggle on the Previews readiness card must flip to False
        literal — not just 'toward recommended'."""
        with patch("media_preview_generator.servers.plex_connection.requests.put") as put:
            put.return_value = MagicMock(raise_for_status=MagicMock())
            targets = [{"flag": "FSEventLibraryUpdatesEnabled", "value": False, "library_ids": None}]
            results = plex_wrapper.apply_flag_values(targets)

        assert results == {":FSEventLibraryUpdatesEnabled": "ok"}
        assert put.call_count == 1
        # PUT carries the explicit "false" — not "true" (recommended).
        assert put.call_args.kwargs["params"] == {"FSEventLibraryUpdatesEnabled": "false"}

    def test_empty_targets_returns_empty(self, plex_wrapper):
        assert plex_wrapper.apply_flag_values([]) == {}


class TestPlexVendorExtractionStatus:
    """``get_vendor_extraction_status``: what the per-library "Plex's own previews" rows on Setup Health are built
    on."""

    def _make_section(self, *, key, title, bif_on, type="movie"):
        """Build a MagicMock section shaped like plexapi's LibrarySection.

        ``section.settings()`` returns a one-element list whose
        ``enableBIFGeneration`` Setting carries the ``bif_on`` value.
        ``type`` mirrors plexapi's instance attribute — ``movie`` /
        ``show`` / ``artist`` / ``photo``.
        """
        bif_setting = MagicMock()
        bif_setting.id = "enableBIFGeneration"
        bif_setting.value = bif_on
        section = MagicMock()
        section.key = key
        section.title = title
        section.type = type
        section.settings = MagicMock(return_value=[bif_setting])
        return section

    def test_libraries_are_classified_by_their_setting(self, plex_wrapper):
        plex = MagicMock()
        plex.library.sections.return_value = [
            self._make_section(key=1, title="Movies", bif_on=True),
            self._make_section(key=2, title="TV", bif_on=False, type="show"),
        ]
        plex_wrapper._plex = plex

        status = plex_wrapper.get_vendor_extraction_status()

        assert [(lib["name"], lib["state"]) for lib in status["libraries"]] == [
            ("Movies", "extracting"),
            ("TV", "stopped"),
        ]
        assert status["skipped_count"] == 0

    @pytest.mark.parametrize(
        ("settings", "reason"),
        [
            ({"side_effect": RuntimeError("malformed XML")}, "malformed XML"),
            ({"return_value": []}, "Plex didn't list this library's setting"),
        ],
        ids=["read-failed", "setting-absent"],
    )
    def test_a_library_whose_setting_cant_be_read_is_unreadable(self, plex_wrapper, settings, reason):
        broken = MagicMock(key=99, title="Broken", type="movie")
        broken.settings = MagicMock(**settings)
        plex = MagicMock()
        plex.library.sections.return_value = [broken]
        plex_wrapper._plex = plex

        with patch(
            "media_preview_generator.servers.plex_client.retry_plex_call", side_effect=lambda f, *a, **k: f(*a, **k)
        ):
            status = plex_wrapper.get_vendor_extraction_status()

        assert status["libraries"] == [{"key": "99", "name": "Broken", "state": "unreadable", "reason": reason}]
        assert status["skipped_count"] == 1
        assert status["total"] == 1

    def test_a_library_list_that_cant_be_read_raises(self, plex_wrapper):
        plex = MagicMock()
        plex.library.sections.side_effect = RuntimeError("unauthorized")
        plex_wrapper._plex = plex

        with patch(
            "media_preview_generator.servers.plex_client.retry_plex_call", side_effect=lambda f, *a, **k: f(*a, **k)
        ):
            with pytest.raises(RuntimeError, match="unauthorized"):
                plex_wrapper.get_vendor_extraction_status()

    def test_skips_non_video_library_types(self, plex_wrapper):
        """Music (``artist``) and photo (``photo``) sections are left out of the vendor-extraction audit (#237).

        They have no ``enableBIFGeneration`` toggle in Plex's UI, so a row would tell the user to change a setting
        that doesn't exist.
        ``settings()`` is asserted NOT to be called on the non-video
        sections — proves the filter runs before the (potentially slow)
        per-library HTTP probe.
        """
        movies = self._make_section(key=1, title="Movies", bif_on=True, type="movie")
        shows = self._make_section(key=2, title="TV", bif_on=False, type="show")
        music = self._make_section(key=3, title="Music", bif_on=True, type="artist")
        photos = self._make_section(key=4, title="Photos", bif_on=True, type="photo")
        plex = MagicMock()
        plex.library.sections.return_value = [movies, shows, music, photos]
        plex_wrapper._plex = plex

        status = plex_wrapper.get_vendor_extraction_status()

        names = {lib["name"] for lib in status["libraries"]}
        assert names == {"Movies", "TV"}, status
        # extracting_count + stopped_count must reflect ONLY the video
        # libraries — the filter sits before the state classification, so
        # music/photos don't inflate any of the aggregate counters.
        assert status["extracting_count"] == 1
        assert status["stopped_count"] == 1
        assert status["skipped_count"] == 0
        assert status["total"] == 2
        # Non-video sections must be skipped BEFORE the settings probe —
        # we shouldn't even hit Plex for them.
        music.settings.assert_not_called()
        photos.settings.assert_not_called()

    def test_set_vendor_extraction_skips_non_video_library_types(self, plex_wrapper, monkeypatch):
        """Defense-in-depth: ``set_vendor_extraction`` must NOT write
        ``enableBIFGeneration`` on music/photo sections even when called
        with ``library_ids=None`` (server-wide apply). The UI never
        targets non-video libraries because ``get_vendor_extraction_status``
        filters them out, but external API callers (Tdarr / curl /
        bookmarklet) can still hit the write endpoint with no
        library_ids, so the write skips them too, as the Emby and Jellyfin writes do.
        """
        movies = self._make_section(key=1, title="Movies", bif_on=True, type="movie")
        music = self._make_section(key=3, title="Music", bif_on=True, type="artist")
        photos = self._make_section(key=4, title="Photos", bif_on=True, type="photo")
        plex = MagicMock()
        plex.library.sections.return_value = [movies, music, photos]
        plex_wrapper._plex = plex

        # library_ids=None → "every library on this server"
        put = record_pref_writes(monkeypatch)

        plex_wrapper.set_vendor_extraction(scan_extraction=False, library_ids=None)

        put.assert_called_once_with("/library/sections/1/prefs?enableBIFGeneration=0")


class TestPlexLibrariesWithPreviewsOffHere:
    """Plex's own previews are the only ones a library has when this app makes none there."""

    @pytest.fixture
    def server(self, plex_server_under_test):
        sections = [("1", "/tv"), ("2", "/youtube"), ("3", "/unsaved"), ("4", "/tv/kids")]
        plex_server_under_test.connect.return_value.library.sections.return_value = [
            MagicMock(key=key, title=key, type="show", locations=[folder]) for key, folder in sections
        ]
        plex_server_under_test._server_config.libraries = [
            Library(id=key, name=key, remote_paths=(folder,), enabled=key == "1")
            for key, folder in sections
            if key != "3"
        ]
        return plex_server_under_test

    def test_they_have_no_row(self, server):
        listed = server.get_vendor_extraction_status()["libraries"]

        # "4" is off too, but its videos are also in "1".
        assert [library["key"] for library in listed] == ["1", "4"]

    def test_a_change_for_every_library_leaves_them_alone(self, server):
        assert server.set_vendor_extraction(scan_extraction=False) == {"1": "ok", "4": "ok"}

    def test_a_request_that_names_one_changes_it(self, server):
        assert server.set_vendor_extraction(scan_extraction=True, library_ids=["2"]) == {"2": "ok"}


class TestPlexSetVendorExtraction:
    """``set_vendor_extraction``: what is written to each library's own settings."""

    @staticmethod
    def _two_video_libraries(server):
        conn = server.connect.return_value
        conn.library.sections.return_value = [MagicMock(key="1", type="movie"), MagicMock(key="2", type="show")]
        return conn

    @pytest.mark.parametrize(("scan_extraction", "value"), [(False, 0), (True, 1)], ids=["off", "on"])
    def test_every_video_library_gets_the_value_asked_for(self, plex_server_under_test, scan_extraction, value):
        conn = self._two_video_libraries(plex_server_under_test)

        results = plex_server_under_test.set_vendor_extraction(scan_extraction=scan_extraction)

        assert results == {"1": "ok", "2": "ok"}
        assert conn.put.call_args_list == [
            call(f"/library/sections/{key}/prefs?enableBIFGeneration={value}") for key in ("1", "2")
        ]

    def test_library_ids_limit_which_libraries_are_written(self, plex_server_under_test):
        conn = self._two_video_libraries(plex_server_under_test)

        results = plex_server_under_test.set_vendor_extraction(scan_extraction=False, library_ids=["2"])

        assert results == {"2": "ok"}
        conn.put.assert_called_once_with("/library/sections/2/prefs?enableBIFGeneration=0")

    def test_one_refused_library_does_not_stop_the_next(self, plex_server_under_test):
        conn = self._two_video_libraries(plex_server_under_test)
        conn.put.side_effect = [RuntimeError("(400) bad_request"), None]

        results = plex_server_under_test.set_vendor_extraction(scan_extraction=False)

        assert results == {"1": "error: (400) bad_request", "2": "ok"}

    def test_a_library_list_that_cant_be_read_writes_nothing(self, plex_server_under_test):
        conn = plex_server_under_test.connect.return_value
        conn.library.sections.side_effect = RuntimeError("unauthorized")

        results = plex_server_under_test.set_vendor_extraction(scan_extraction=False)

        assert results == {"_global": "failed to list sections: unauthorized"}
        conn.put.assert_not_called()


class TestPlexPreviewsReadiness:
    """Plex's new unified previews_readiness envelope."""

    _NO_EXTRACTION = {"extracting_count": 0, "stopped_count": 0, "skipped_count": 0, "total": 0}
    _FSEVENTS_ON = {
        "FSEventLibraryUpdatesEnabled": True,
        "FSEventLibraryPartialScanEnabled": True,
        "ScheduledLibraryUpdatesEnabled": True,
    }

    def _readiness(self, plex_wrapper, *, prefs=None, extraction=None, connection=None):
        """Run ``previews_readiness`` with the connection, the server prefs and the vendor-extraction probe stubbed.

        ``extraction`` is the probe's answer; an exception is raised instead.
        """
        with (
            patch.object(PlexServer, "test_connection") as tc,
            patch("media_preview_generator.servers.plex_connection.requests.get") as prefs_get,
            patch.object(PlexServer, "get_vendor_extraction_status") as vs,
        ):
            tc.return_value = connection or ConnectionResult(ok=True, message="Connected")
            prefs_get.return_value = _prefs_response(**(prefs or {}))
            if isinstance(extraction, Exception):
                vs.side_effect = extraction
            else:
                vs.return_value = self._NO_EXTRACTION if extraction is None else extraction
            return plex_wrapper.previews_readiness()

    def test_unreadable_settings_give_one_row_and_no_verdicts(self, plex_wrapper, tmp_path):
        plex_wrapper.server_config.output["plex_config_folder"] = str(tmp_path)
        failure = requests.ConnectionError("no route to http://bob:hunter2@plex")

        with (
            patch.object(PlexServer, "test_connection", return_value=ConnectionResult(ok=True, message="Connected")),
            patch("media_preview_generator.servers.plex_connection.requests.get", side_effect=failure),
            patch.object(PlexServer, "get_vendor_extraction_status", return_value=self._NO_EXTRACTION),
        ):
            payload = plex_wrapper.previews_readiness()

        section = next(s for s in payload["sections"] if s["id"] == "library_settings")
        assert section["ok"] is False
        assert section["severity"] == "recommended"
        [row] = section["checks"]
        assert row["id"] == "library_settings_read"
        assert row["reason"].startswith("Couldn't read this server's settings: no route to")
        assert "hunter2" not in row["reason"]
        assert row["actions"] == {}

    def test_library_name_is_html_escaped_in_confirm_bodies(self, plex_wrapper, tmp_path):
        """The frontend renders confirm.body with innerHTML, so a hostile library name must not pass through raw."""
        plex_wrapper.server_config.output["plex_config_folder"] = str(tmp_path)
        evil = "<img src=x onerror=alert(1)>"

        payload = self._readiness(
            plex_wrapper,
            prefs={"FSEventLibraryUpdatesEnabled": True},
            extraction={
                "extracting_count": 1,
                "stopped_count": 0,
                "skipped_count": 0,
                "total": 1,
                "libraries": [{"key": "1", "name": evil, "state": "extracting"}],
            },
        )

        vendor = next(s for s in payload["sections"] if s["id"] == "vendor_extraction")
        check = vendor["checks"][0]
        for action in ("disable", "enable"):
            body = check["actions"][action]["confirm"]["body"]
            assert "<img" not in body
            assert "&lt;img src=x onerror=alert(1)&gt;" in body

    def test_unified_envelope_shape(self, plex_wrapper, tmp_path):
        """Payload must carry vendor/overall_ok/sections[]; sections
        include connection, version, library_settings (FSEvent prefs),
        plex_config_folder, vendor_extraction, path_mappings."""
        # Point config folder at a writable tmp_path so the folder probe
        # returns ok.
        plex_wrapper.server_config.output["plex_config_folder"] = str(tmp_path)

        payload = self._readiness(
            plex_wrapper,
            prefs=self._FSEVENTS_ON,
            extraction={"extracting_count": 0, "stopped_count": 2, "skipped_count": 0, "total": 2},
            connection=ConnectionResult(
                ok=True, server_id="m", server_name="Plex", version="1.40.0.0", message="Connected"
            ),
        )

        assert payload["vendor"] == "plex"
        section_ids = [s["id"] for s in payload["sections"]]
        # Plex-specific sections must appear.
        for required in (
            "connection",
            "version",
            "library_settings",
            "plex_config_folder",
            "vendor_extraction",
            "path_mappings",
        ):
            assert required in section_ids, f"missing {required}"
        # Plex-only sections that shouldn't appear (no plugin, no geometry).
        assert "plugin" not in section_ids
        assert "server_options" not in section_ids
        # Healthy wiring → overall_ok.
        assert payload["overall_ok"] is True

    def test_loudness_health_gets_plexs_prefs(self, plex_wrapper):
        with (
            patch.object(PlexServer, "test_connection") as tc,
            patch("media_preview_generator.servers.plex_connection.requests.get") as prefs_get,
            patch.object(PlexServer, "get_vendor_extraction_status", return_value={}),
            patch("media_preview_generator.servers.loudness_readiness.loudness_readiness_section") as loudness,
        ):
            tc.return_value = ConnectionResult(ok=True, server_id="m", server_name="Plex", version="1.43.4.0")
            prefs_get.return_value = _prefs_response(LoudnessAnalysisBehavior="scheduled")
            plex_wrapper.previews_readiness()
        assert loudness.call_args.args[2]["LoudnessAnalysisBehavior"] == "scheduled"

    def test_plex_config_folder_probe_never_writes(self, plex_wrapper, tmp_path):
        """The plex_config_folder readiness probe writes nothing: it must never leave files in the user's
        ``Media/localhost`` tree."""
        plex_wrapper.server_config.output["plex_config_folder"] = str(tmp_path)

        # Patch every filesystem WRITE primitive to error — if the
        # probe tries to use any of them, the test fails.
        with (
            patch("builtins.open", side_effect=AssertionError("probe must not open files")),
            patch("os.makedirs", side_effect=AssertionError("probe must not create dirs")),
            patch("tempfile.TemporaryFile", side_effect=AssertionError("probe must not use tempfile")),
            patch("tempfile.NamedTemporaryFile", side_effect=AssertionError("probe must not use NamedTemporaryFile")),
            patch("tempfile.mkstemp", side_effect=AssertionError("probe must not use mkstemp")),
            patch("os.chmod", side_effect=AssertionError("probe must not chmod")),
            patch.object(PlexServer, "test_connection") as tc,
            patch("media_preview_generator.servers.plex_connection.requests.get") as prefs_get,
            patch.object(PlexServer, "get_vendor_extraction_status") as vs,
        ):
            tc.return_value = ConnectionResult(ok=True, message="Connected")
            prefs_get.return_value = _prefs_response()
            vs.return_value = {"extracting_count": 0, "stopped_count": 0, "skipped_count": 0, "total": 0}

            payload = plex_wrapper.previews_readiness()

        # Probe should have succeeded using os.access only.
        folder_section = next(s for s in payload["sections"] if s["id"] == "plex_config_folder")
        assert folder_section["ok"] is True

    @pytest.mark.parametrize(
        ("folder", "writable", "ok", "current", "reason"),
        [
            ("", True, False, "unset", "Plex config folder is not configured."),
            ("here", False, False, "read-only", "is not writable by this process"),
            ("here", True, True, "writable", None),
        ],
        ids=["unset", "read-only", "writable"],
    )
    def test_config_folder_row_says_what_is_wrong(self, plex_wrapper, tmp_path, folder, writable, ok, current, reason):
        plex_wrapper.server_config.output["plex_config_folder"] = str(tmp_path) if folder else ""

        # os.access rather than chmod: the read-only case also has to hold when the tests run as root.
        with patch("os.access", return_value=writable):
            payload = self._readiness(plex_wrapper)

        section = next(s for s in payload["sections"] if s["id"] == "plex_config_folder")
        [row] = section["checks"]
        assert (section["ok"], row["ok"], row["current"]) == (ok, ok, current)
        if reason is None:
            assert row["reason"] is None
        else:
            assert reason in row["reason"]

    def test_a_mapping_to_a_missing_folder_is_named(self, plex_wrapper, tmp_path):
        missing = str(tmp_path / "gone")
        plex_wrapper.server_config.output["plex_config_folder"] = str(tmp_path)
        plex_wrapper.server_config.path_mappings = [
            {"plex_prefix": "/data", "local_prefix": str(tmp_path)},
            {"plex_prefix": "/tv", "local_prefix": missing},
        ]

        payload = self._readiness(plex_wrapper)

        section = next(s for s in payload["sections"] if s["id"] == "path_mappings")
        [row] = section["checks"]
        assert (section["ok"], row["ok"], row["current"], row["recommended"]) == (False, False, 1, 2)
        assert row["reason"] == f"1 mapping folder(s) missing in this container: {missing}"

    def test_plex_config_folder_reports_missing(self, plex_wrapper):
        """Folder that doesn't exist → ok=False + a clear reason."""
        plex_wrapper.server_config.output["plex_config_folder"] = "/nonexistent/path/that/is/not/there"

        payload = self._readiness(plex_wrapper)

        folder_section = next(s for s in payload["sections"] if s["id"] == "plex_config_folder")
        assert folder_section["ok"] is False
        row = folder_section["checks"][0]
        assert "does not exist" in (row["reason"] or "")
        assert payload["overall_ok"] is False

    def test_misset_prefs_emit_actionable_rows(self, plex_wrapper, tmp_path):
        """Matrix coverage: walk the ok=False branch. When an FSEvent
        pref is mis-set, the row's `actions.enable.args` must carry
        `{flag, value: True}` — no library_ids (server-wide).

        Plex prefs are server-wide, so the action names no library."""
        plex_wrapper.server_config.output["plex_config_folder"] = str(tmp_path)

        # FSEventLibraryUpdatesEnabled mis-set: should surface as a row with an enable action.
        payload = self._readiness(plex_wrapper, prefs={**self._FSEVENTS_ON, "FSEventLibraryUpdatesEnabled": False})

        library_section = next(s for s in payload["sections"] if s["id"] == "library_settings")
        assert library_section["ok"] is False
        # Every FSEvent pref is only "recommended", so a failing one never gates overall_ok (#237).
        assert library_section["severity"] == "recommended"

        bad_row = next(c for c in library_section["checks"] if c["meta"].get("flag") == "FSEventLibraryUpdatesEnabled")
        assert bad_row["ok"] is False
        assert bad_row["severity"] == "recommended"
        enable = bad_row["actions"]["enable"]
        assert enable["action"] == "apply_flag"
        # Plex prefs are server-wide — no library_ids in args.
        assert enable["args"] == {"flag": "FSEventLibraryUpdatesEnabled", "value": True}
        # Recommended-only failure → overall_ok stays True (only critical
        # checks gate the overall verdict). True blockers (connection,
        # config folder unwritable) still fail overall_ok independently.
        assert payload["overall_ok"] is True

    def test_vendor_extraction_emits_per_library_rows_when_some_extracting(self, plex_wrapper, tmp_path):
        """The vendor_extraction section has one actionable row per library.

        One aggregate "stopped on N/M" row would not say which libraries still have Plex's BIF generation on, and
        its button could only switch all of them. Each row carries its current value, "recommended" severity and
        a disable action for ``library_ids: [section_key]``.
        """
        plex_wrapper.server_config.output["plex_config_folder"] = str(tmp_path)

        payload = self._readiness(
            plex_wrapper,
            prefs=self._FSEVENTS_ON,
            extraction={
                "extracting_count": 1,
                "stopped_count": 1,
                "skipped_count": 1,
                "total": 3,
                "libraries": [
                    {"key": "1", "name": "Movies", "state": "extracting"},
                    {"key": "2", "name": "TV", "state": "stopped"},
                    {"key": "3", "name": "4K Movies", "state": "unreadable", "reason": "timed out"},
                ],
            },
        )

        vendor = next(s for s in payload["sections"] if s["id"] == "vendor_extraction")
        # Section flips ok=False because at least one library is still
        # extracting; severity stays "recommended" (not critical) so the
        # overall_ok gate isn't tripped — Plex's own pass overwrites our
        # output but doesn't break playback.
        assert vendor["ok"] is False
        assert vendor["severity"] == "recommended"

        assert len(vendor["checks"]) == 3, [c["id"] for c in vendor["checks"]]

        movies = next(c for c in vendor["checks"] if c["label"].startswith("Movies"))
        assert movies["ok"] is False
        assert movies["severity"] == "recommended"
        # Boolean current/recommended so the new UI can render "On" vs
        # "Off" with a side-by-side mismatch tint instead of opaque
        # strings like "stopped on 1/2".
        assert movies["current"] is True
        assert movies["recommended"] is False
        # Both actions name one library: a server-wide action would switch the other libraries too.
        assert movies["actions"]["disable"]["args"] == {"scan_extraction": False, "library_ids": ["1"]}
        assert movies["actions"]["enable"]["args"] == {"scan_extraction": True, "library_ids": ["1"]}

        tv = next(c for c in vendor["checks"] if c["label"].startswith("TV"))
        assert tv["ok"] is True
        assert tv["current"] is False
        assert tv["recommended"] is False
        assert tv["actions"]["disable"]["args"] == {"scan_extraction": False, "library_ids": ["2"]}

        unread = next(c for c in vendor["checks"] if c["id"] == "vendor_extraction_unreadable:3")
        assert unread["label"].startswith("4K Movies")
        assert (unread["ok"], unread["severity"], unread["current"]) == (False, "recommended", "unknown")
        assert unread["reason"] == "Couldn't read this library's setting: timed out. Click Check again."
        assert unread["actions"] == {}
        assert not any("custom agent" in c["explanation"] for c in vendor["checks"])
        # Recommended-only failures must not trip the critical gate.
        assert payload["overall_ok"] is True

    def test_vendor_extraction_probe_failure_is_not_green(self, plex_wrapper, tmp_path):
        """A library list that can't be read is a failing row the page shows (it hides plain 'info' rows)."""
        plex_wrapper.server_config.output["plex_config_folder"] = str(tmp_path)
        plex = MagicMock()
        plex.library.sections.side_effect = RuntimeError("boom")
        plex_wrapper._plex = plex

        with (
            patch.object(PlexServer, "test_connection", return_value=ConnectionResult(ok=True, message="Connected")),
            patch("media_preview_generator.servers.plex_connection.requests.get") as get,
            patch(
                "media_preview_generator.servers.plex_client.retry_plex_call", side_effect=lambda f, *a, **k: f(*a, **k)
            ),
        ):
            get.return_value = _prefs_response(**self._FSEVENTS_ON)
            payload = plex_wrapper.previews_readiness()

        vendor = next(s for s in payload["sections"] if s["id"] == "vendor_extraction")
        assert vendor["ok"] is False
        assert vendor["severity"] == "recommended"
        row = vendor["checks"][0]
        assert row["ok"] is False
        assert row["severity"] == "recommended"
        assert "boom" in (row["reason"] or "")
        assert row["current"] == "unknown (probe failed)"


class TestPreferenceWrites:
    """Every change to Plex's settings goes through one writer: it masks the error and forgets the cached jobs."""

    CACHED = (1e12, plex_scheduled_jobs.PlexJobSettings({}, {}, None, None))

    def test_a_refused_library_write_is_reported_with_the_password_masked(self, plex_server_under_test):
        conn = plex_server_under_test.connect.return_value
        conn.library.sections.return_value = [MagicMock(key="1", type="movie")]
        conn.put.side_effect = RuntimeError("(400) bad_request; http://bob:hunter2@plex:32400/x")

        results = plex_server_under_test.set_vendor_extraction(scan_extraction=False)

        assert results["1"].startswith("error: (400) bad_request")
        assert "hunter2" not in results["1"]
        conn.put.assert_called_once()

    def test_a_write_carries_the_token_timeout_and_verify_ssl(self, mock_config):
        mock_config.plex_url, mock_config.plex_token = "http://plex:32400/", "tok-123"
        mock_config.plex_timeout, mock_config.plex_verify_ssl = 17, False
        server = PlexServer(plex_server_config(mock_config))

        with patch("media_preview_generator.servers.plex_connection.requests.put") as put:
            assert server.set_loudness_analysis_never() is None

        put.assert_called_once_with(
            "http://plex:32400/:/prefs",
            headers={"X-Plex-Token": "tok-123"},
            timeout=17,
            verify=False,
            params={"LoudnessAnalysisBehavior": "never"},
        )

    @pytest.mark.parametrize("fails", [False, True])
    @pytest.mark.parametrize(
        "write",
        [
            lambda server: server.set_loudness_analysis_never(),
            lambda server: server.set_voice_activity_never(),
            lambda server: server.set_marker_detection_never(["intro"]),
            lambda server: server.set_jobs_for_previews({"GenerateVADBehavior": "asap"}),
            lambda server: server.turn_on_library_marker_detection("2", ["enableCreditsMarkerGeneration"]),
            lambda server: server.set_library_loudness_analysis_off(["2"]),
            lambda server: server.set_vendor_extraction(scan_extraction=False),
            lambda server: server.apply_flag_values([{"flag": "ScheduledLibraryUpdatesEnabled", "value": True}]),
        ],
        ids=["loudness", "voice", "markers", "jobs", "library-markers", "library-loudness", "bif", "flag"],
    )
    def test_the_cached_job_settings_are_forgotten(self, plex_server_under_test, monkeypatch, write, fails):
        conn = plex_server_under_test.connect.return_value
        conn.library.sections.return_value = [MagicMock(key="2", type="show", title="TV")]
        error = RuntimeError("refused") if fails else None
        conn.put.side_effect = error
        monkeypatch.setitem(plex_scheduled_jobs._cache, "plex-test", self.CACHED)

        write(plex_server_under_test)

        assert "plex-test" not in plex_scheduled_jobs._cache
