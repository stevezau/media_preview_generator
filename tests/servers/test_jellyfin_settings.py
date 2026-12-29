"""Jellyfin's library settings: the health check and the writes that fix or set them."""

# ruff: noqa: F811 - imported fixtures

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.servers import (
    JellyfinServer,
)
from media_preview_generator.servers._embyish_health import LibrarySettingsError
from tests.helpers.jellyfin_server import jelly  # noqa: F401 - fixtures


class TestSettingsHealth:
    """check_settings_health surfaces every mis-set preview-relevant flag."""

    def test_no_issues_when_all_recommended_with_plugin(self, jelly):
        """Mode A (plugin installed): scan-extraction OFF is recommended."""
        jelly._media_preview_bridge_installed = True
        all_good = {
            "EnableTrickplayImageExtraction": True,
            "SaveTrickplayWithMedia": True,
            "ExtractTrickplayImagesDuringLibraryScan": False,  # off — plugin handles activation
            "EnableRealtimeMonitor": True,
        }
        with patch.object(JellyfinServer, "_request") as req:
            req.return_value = MagicMock(
                status_code=200,
                json=MagicMock(return_value=[{"Name": "Movies", "ItemId": "1", "LibraryOptions": all_good}]),
                raise_for_status=MagicMock(),
            )
            issues = jelly.check_settings_health()
        assert issues == []

    def test_no_issues_when_all_recommended_without_plugin(self, jelly):
        """Mode B (no plugin): scan-extraction ON is recommended — it's what
        triggers TrickplayProvider to adopt our existing tiles on scan."""
        jelly._media_preview_bridge_installed = False
        all_good = {
            "EnableTrickplayImageExtraction": True,
            "SaveTrickplayWithMedia": True,
            "ExtractTrickplayImagesDuringLibraryScan": True,  # ON — needed for adoption
            "EnableRealtimeMonitor": True,
        }
        with patch.object(JellyfinServer, "_request") as req:
            req.return_value = MagicMock(
                status_code=200,
                json=MagicMock(return_value=[{"Name": "Movies", "ItemId": "1", "LibraryOptions": all_good}]),
                raise_for_status=MagicMock(),
            )
            issues = jelly.check_settings_health()
        assert issues == []

    def test_scan_extraction_recommendation_flips_with_plugin_state(self, jelly):
        """Pin the plugin-aware flag: same library options render as OK or
        as an issue depending solely on whether the plugin is installed."""
        options = {
            "EnableTrickplayImageExtraction": True,
            "SaveTrickplayWithMedia": True,
            "ExtractTrickplayImagesDuringLibraryScan": False,  # Mode A: fine, Mode B: wrong
            "EnableRealtimeMonitor": True,
        }

        def _one_lib_response(*a, **kw):
            return MagicMock(
                status_code=200,
                json=MagicMock(return_value=[{"Name": "Movies", "ItemId": "1", "LibraryOptions": options}]),
                raise_for_status=MagicMock(),
            )

        # Plugin installed → flag=False is the recommendation → no issue.
        jelly._media_preview_bridge_installed = True
        with patch.object(JellyfinServer, "_request", side_effect=_one_lib_response):
            issues_with_plugin = jelly.check_settings_health()
        assert issues_with_plugin == []

        # Plugin absent → flag=False is wrong (Mode B needs True for
        # scan-nudge adoption) → issue raised.
        jelly._media_preview_bridge_installed = False
        with patch.object(JellyfinServer, "_request", side_effect=_one_lib_response):
            issues_without_plugin = jelly.check_settings_health()
        assert any(
            i.flag == "ExtractTrickplayImagesDuringLibraryScan" and i.recommended is True for i in issues_without_plugin
        )

    def test_reports_each_misset_flag_per_library(self, jelly):
        # Pin plugin-installed path so scan-extraction=False is the
        # expected recommendation. Without this, the per-library issue
        # count depends on plugin state (covered separately above).
        jelly._media_preview_bridge_installed = True
        bad_critical = {
            "EnableTrickplayImageExtraction": False,  # critical
            "SaveTrickplayWithMedia": False,  # critical
            "ExtractTrickplayImagesDuringLibraryScan": True,  # recommended (with plugin: want False)
            "EnableRealtimeMonitor": False,  # recommended
        }
        movies_good_except_realtime = {
            "EnableTrickplayImageExtraction": True,
            "SaveTrickplayWithMedia": True,
            "ExtractTrickplayImagesDuringLibraryScan": False,
            "EnableRealtimeMonitor": False,  # only this one wrong
        }
        with patch.object(JellyfinServer, "_request") as req:
            req.return_value = MagicMock(
                status_code=200,
                json=MagicMock(
                    return_value=[
                        {"Name": "Movies", "ItemId": "m", "LibraryOptions": movies_good_except_realtime},
                        {"Name": "TV", "ItemId": "t", "LibraryOptions": bad_critical},
                    ]
                ),
                raise_for_status=MagicMock(),
            )
            issues = jelly.check_settings_health()

        # Movies: 1 issue (Realtime). TV: 4 issues (all of them).
        movies_issues = [i for i in issues if i.library_id == "m"]
        tv_issues = [i for i in issues if i.library_id == "t"]
        assert len(movies_issues) == 1
        assert movies_issues[0].flag == "EnableRealtimeMonitor"
        assert movies_issues[0].severity == "recommended"
        assert len(tv_issues) == 4

        critical_flags = {i.flag for i in tv_issues if i.severity == "critical"}
        assert critical_flags == {"EnableTrickplayImageExtraction", "SaveTrickplayWithMedia"}

    def test_a_failed_read_raises_and_is_not_a_clean_bill(self, jelly):
        with (
            patch.object(JellyfinServer, "_request", side_effect=RuntimeError("offline")),
            pytest.raises(LibrarySettingsError, match="Couldn't read library settings: offline"),
        ):
            jelly.check_settings_health()


class TestApplyRecommendedSettings:
    """Apply step writes only the flags actually needing change."""

    def test_writes_only_misset_flags_back(self, jelly):
        # The audit endpoint will surface a single issue (Realtime off)
        # — the apply path must flip THAT flag (and only that flag) on
        # the library. Other flags retain their current values in the
        # POST'd LibraryOptions because Jellyfin's update endpoint is a
        # wholesale replace, not a diff.
        #
        # Pin plugin-installed → scan-extraction=False is the
        # recommendation, keeping this test insensitive to plugin state
        # (covered separately in TestSettingsHealth).
        jelly._media_preview_bridge_installed = True
        bad_realtime = {
            "EnableTrickplayImageExtraction": True,
            "SaveTrickplayWithMedia": True,
            "ExtractTrickplayImagesDuringLibraryScan": False,
            "EnableRealtimeMonitor": False,
            "SomeUnrelatedFlag": "preserve_me",
        }
        get_response = MagicMock(
            status_code=200,
            json=MagicMock(return_value=[{"Name": "Movies", "ItemId": "1", "LibraryOptions": bad_realtime}]),
            raise_for_status=MagicMock(),
        )
        post_response = MagicMock(status_code=204, raise_for_status=MagicMock())

        def fake_request(method, url, **kwargs):
            if method == "GET":
                return get_response
            if method == "POST":
                return post_response
            raise AssertionError(f"unexpected {method} {url}")

        with patch.object(JellyfinServer, "_request", side_effect=fake_request) as req:
            results = jelly.apply_recommended_settings()

        # Only EnableRealtimeMonitor was wrong; no other rows in results.
        assert results == {"1:EnableRealtimeMonitor": "ok"}

        # And the POSTed body kept SomeUnrelatedFlag intact (replace,
        # not diff) and only flipped EnableRealtimeMonitor.
        post_call = next(c for c in req.call_args_list if c.args[0] == "POST")
        sent_options = post_call.kwargs["json_body"]["LibraryOptions"]
        assert sent_options["EnableRealtimeMonitor"] is True
        assert sent_options["SomeUnrelatedFlag"] == "preserve_me"
        # ``results`` lists only the flags reported as changed, so also check the body left the other critical
        # flags alone.
        assert sent_options["EnableTrickplayImageExtraction"] is True, (
            "apply changed EnableTrickplayImageExtraction, which wasn't mis-set"
        )
        assert sent_options["SaveTrickplayWithMedia"] is True
        assert sent_options["ExtractTrickplayImagesDuringLibraryScan"] is False

    def test_skips_libraries_already_correct(self, jelly):
        # Both libraries fine — apply makes zero POSTs and returns {}.
        # Pin plugin-installed so scan-ext=False matches the recommendation.
        jelly._media_preview_bridge_installed = True
        all_good = {
            "EnableTrickplayImageExtraction": True,
            "SaveTrickplayWithMedia": True,
            "ExtractTrickplayImagesDuringLibraryScan": False,
            "EnableRealtimeMonitor": True,
        }
        with patch.object(JellyfinServer, "_request") as req:
            req.return_value = MagicMock(
                status_code=200,
                json=MagicMock(
                    return_value=[
                        {"Name": "Movies", "ItemId": "1", "LibraryOptions": all_good},
                        {"Name": "TV", "ItemId": "2", "LibraryOptions": all_good},
                    ]
                ),
                raise_for_status=MagicMock(),
            )
            results = jelly.apply_recommended_settings()

        assert results == {}
        # Only the GET fired, no POST attempts.
        post_calls = [c for c in req.call_args_list if c.args[0] == "POST"]
        assert post_calls == []

    def test_flag_filter_restricts_target(self, jelly):
        # Caller asks for only EnableRealtimeMonitor — even though
        # other flags are also wrong, leave them alone.
        all_wrong = {
            "EnableTrickplayImageExtraction": False,  # would be touched if not filtered
            "SaveTrickplayWithMedia": False,
            "ExtractTrickplayImagesDuringLibraryScan": True,
            "EnableRealtimeMonitor": False,
        }
        get_response = MagicMock(
            status_code=200,
            json=MagicMock(return_value=[{"Name": "Movies", "ItemId": "1", "LibraryOptions": all_wrong}]),
            raise_for_status=MagicMock(),
        )
        post_response = MagicMock(status_code=204, raise_for_status=MagicMock())

        def fake_request(method, url, **kwargs):
            return get_response if method == "GET" else post_response

        with patch.object(JellyfinServer, "_request", side_effect=fake_request) as req:
            results = jelly.apply_recommended_settings(flags=["EnableRealtimeMonitor"])

        assert results == {"1:EnableRealtimeMonitor": "ok"}
        post_call = next(c for c in req.call_args_list if c.args[0] == "POST")
        sent_options = post_call.kwargs["json_body"]["LibraryOptions"]
        # Only the filtered flag flipped; the others left at False/True.
        assert sent_options["EnableRealtimeMonitor"] is True
        assert sent_options["EnableTrickplayImageExtraction"] is False
        assert sent_options["SaveTrickplayWithMedia"] is False
        assert sent_options["ExtractTrickplayImagesDuringLibraryScan"] is True


class TestApplyFlagValues:
    """apply_flag_values sets flags to explicit values across libraries.

    Symmetric with apply_recommended_settings but accepts explicit
    booleans so disable-toggles on the Previews readiness card work.
    """

    def test_flips_flag_away_from_recommended(self, jelly):
        """Users need to DISABLE flags too — not just flip them to recommended.
        apply_flag_values must accept value=False and forward that."""
        current_options = {
            "EnableTrickplayImageExtraction": True,
            "SaveTrickplayWithMedia": True,
            "ExtractTrickplayImagesDuringLibraryScan": False,
            "EnableRealtimeMonitor": True,
        }
        get_response = MagicMock(
            status_code=200,
            json=MagicMock(return_value=[{"Name": "Movies", "ItemId": "m", "LibraryOptions": current_options}]),
            raise_for_status=MagicMock(),
        )
        post_response = MagicMock(status_code=204, raise_for_status=MagicMock())

        def fake_request(method, url, **kwargs):
            return get_response if method == "GET" else post_response

        targets = [{"flag": "EnableRealtimeMonitor", "value": False, "library_ids": None}]
        with patch.object(JellyfinServer, "_request", side_effect=fake_request) as req:
            results = jelly.apply_flag_values(targets)

        assert results == {"m:EnableRealtimeMonitor": "ok"}
        post_call = next(c for c in req.call_args_list if c.args[0] == "POST")
        sent_options = post_call.kwargs["json_body"]["LibraryOptions"]
        # Explicitly flipped to False — this is the whole point of apply_flag_values.
        assert sent_options["EnableRealtimeMonitor"] is False
        # Other flags preserved (wholesale replace contract).
        assert sent_options["EnableTrickplayImageExtraction"] is True

    def test_scopes_to_specific_library(self, jelly):
        """library_ids=[id] restricts the update to exactly that library."""
        opts = {"EnableRealtimeMonitor": True}
        get_response = MagicMock(
            status_code=200,
            json=MagicMock(
                return_value=[
                    {"Name": "Movies", "ItemId": "m", "LibraryOptions": opts},
                    {"Name": "TV", "ItemId": "t", "LibraryOptions": opts},
                ]
            ),
            raise_for_status=MagicMock(),
        )
        post_response = MagicMock(status_code=204, raise_for_status=MagicMock())

        def fake_request(method, url, **kwargs):
            return get_response if method == "GET" else post_response

        targets = [{"flag": "EnableRealtimeMonitor", "value": False, "library_ids": ["m"]}]
        with patch.object(JellyfinServer, "_request", side_effect=fake_request) as req:
            results = jelly.apply_flag_values(targets)

        # Only Movies got touched.
        assert results == {"m:EnableRealtimeMonitor": "ok"}
        post_calls = [c for c in req.call_args_list if c.args[0] == "POST"]
        assert len(post_calls) == 1
        assert post_calls[0].kwargs["json_body"]["Id"] == "m"

    @pytest.mark.parametrize("refused", [False, True])
    def test_a_librarys_settings_are_saved_together_or_not_at_all(self, jelly, refused):
        # The page counts on it: with only the second one saved, Jellyfin deletes the previews beside the videos.
        flags = ("EnableTrickplayImageExtraction", "SaveTrickplayWithMedia")
        library = {"Name": "Movies", "ItemId": "m", "LibraryOptions": dict.fromkeys(flags, False)}
        posted: list[dict] = []

        def fake_request(method, url, **kwargs):
            if method == "GET":
                return MagicMock(status_code=200, json=MagicMock(return_value=[library]))
            posted.append(kwargs["json_body"])
            return MagicMock(raise_for_status=MagicMock(side_effect=OSError("no") if refused else None))

        with patch.object(JellyfinServer, "_request", side_effect=fake_request):
            results = jelly.apply_flag_values([{"flag": flag, "value": True, "library_ids": ["m"]} for flag in flags])

        assert posted == [{"Id": "m", "LibraryOptions": dict.fromkeys(flags, True)}]
        assert results == {f"m:{flag}": "error: no" if refused else "ok" for flag in flags}

    def test_no_ops_when_flag_already_at_requested_value(self, jelly):
        """Same-value short-circuit — avoids spurious POSTs."""
        opts = {"EnableRealtimeMonitor": False}
        get_response = MagicMock(
            status_code=200,
            json=MagicMock(return_value=[{"Name": "Movies", "ItemId": "m", "LibraryOptions": opts}]),
            raise_for_status=MagicMock(),
        )

        def fake_request(method, url, **kwargs):
            if method == "GET":
                return get_response
            raise AssertionError("POST should NOT be called when state matches")

        with patch.object(JellyfinServer, "_request", side_effect=fake_request):
            targets = [{"flag": "EnableRealtimeMonitor", "value": False, "library_ids": None}]
            results = jelly.apply_flag_values(targets)
        assert results == {}
