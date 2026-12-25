"""What ``run_processing`` hands back, and hands on, for the job runner to judge a job by.

The job runner reads only ``outcome``, ``webhook_resolution``, ``cancelled`` and ``warning``: a run that could do
nothing has to say so in ``warning``, or the job ends as a plain success.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.jobs import orchestrator
from media_preview_generator.processing.types import ProcessableItem

MODULE = "media_preview_generator.jobs.orchestrator"
SETTINGS = "media_preview_generator.web.settings_manager.get_settings_manager"

PLEX = {
    "id": "plex-1",
    "type": "plex",
    "name": "Plex",
    "enabled": True,
    "url": "http://plex:32400",
    "auth": {},
    "libraries": [{"id": "1", "name": "Movies", "enabled": True, "remote_paths": ["/media/Movies"]}],
}


def _config(**overrides) -> SimpleNamespace:
    values = {
        "webhook_paths": None,
        "webhook_source": None,
        "webhook_item_id_hints": None,
        "server_id_filter": None,
        "plex_url": "http://plex:32400",
        "plex_token": "tok",
        "plex_library_ids": None,
        "sort_by": None,
        "gpu_threads": 0,
        "cpu_threads": 1,
        "working_tmp_folder": "/nonexistent/work",
        "library_ids_by_server": None,
        "regenerate_thumbnails": False,
        "regenerated_paths": None,
        "regenerate_only_on": None,
        "webhook_deleted_paths": None,
        "routing_rules": {},
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _run(config, saved_servers, **kwargs):
    with patch(SETTINGS) as settings:
        settings.return_value.get.return_value = saved_servers
        return orchestrator.run_processing(config, selected_gpus=[], **kwargs)


class TestARunThatCouldDoNothingSaysSo:
    @pytest.mark.parametrize(
        "overrides",
        [{}, {"webhook_paths": ["/media/Movies/a.mkv"]}],
        ids=["full-scan", "webhook"],
    )
    @pytest.mark.parametrize("saved", [[], None], ids=["emptied", "never-written"])
    def test_without_a_saved_server_the_old_plex_settings_are_not_used(self, overrides, saved):
        with (
            patch(f"{MODULE}._dispatch_processable_items") as dispatch,
            patch(f"{MODULE}._enumerate_items_for_servers") as listing,
        ):
            result = _run(_config(**overrides), saved)

        dispatch.assert_not_called()
        listing.assert_not_called()
        assert "No media servers are set up" in result["error"]
        assert sum(result["outcome"].values()) == 0

    def test_a_plex_listing_that_raises_fails_the_run(self):
        processor = MagicMock()
        processor.list_canonical_paths.side_effect = ConnectionError("refused")
        with patch("media_preview_generator.processing.get_processor_for", return_value=processor):
            result = _run(_config(), [PLEX])

        assert result["warning"].startswith("Couldn't list items on 1 server(s)")
        assert "ConnectionError: refused" in result["warning"]
        assert "ConnectionError: refused" in result["error"]

    def test_a_webhook_job_without_its_file_list_is_a_warning(self):
        result = _run(_config(webhook_source="sonarr"), [PLEX])

        assert result["error"] == "webhook_paths_missing"
        assert "Send the webhook again" in result["warning"]

    @pytest.mark.parametrize("recently_added", [False, True], ids=["full-scan", "recently-added"])
    def test_a_pin_no_enabled_server_matches_is_a_warning(self, recently_added):
        warnings: list[str] = []
        scan = (
            orchestrator._run_recently_added_multi_server
            if recently_added
            else orchestrator._run_full_scan_multi_server
        )
        with patch(SETTINGS) as settings:
            settings.return_value.get.return_value = [PLEX]
            scan(_config(), selected_gpus=[], server_id_filter="gone", warnings_out=warnings)

        assert warnings == ["No enabled server matches this job's server choice. Nothing was processed."]

    def test_no_picked_server_being_enabled_is_a_warning(self):
        warnings: list[str] = []
        with patch(SETTINGS) as settings:
            settings.return_value.get.return_value = [PLEX]
            orchestrator._run_full_scan_multi_server(
                _config(), selected_gpus=[], library_ids_by_server={"gone": ["1"]}, warnings_out=warnings
            )

        assert warnings[-1] == "None of the servers the scan picked libraries on is enabled. Nothing was processed."

    def test_servers_that_cannot_be_loaded_are_a_warning(self):
        warnings: list[str] = []
        with patch(f"{MODULE}._build_multi_server_registry", return_value=None):
            orchestrator._run_full_scan_multi_server(_config(), selected_gpus=[], warnings_out=warnings)

        assert "Couldn't load the media servers" in warnings[0]

    @pytest.mark.parametrize("recently_added", [False, True], ids=["full-scan", "recently-added"])
    def test_a_run_with_no_server_to_scan_is_an_error(self, recently_added):
        overrides = (
            {"recently_added_since": datetime.now(UTC), "server_id_filter": "gone"}
            if recently_added
            else {"server_id_filter": "gone"}
        )

        result = _run(_config(**overrides), [PLEX])

        assert result["error"] == "No enabled server matches this job's server choice. Nothing was processed."

    def test_one_server_failing_to_list_stays_a_warning(self):
        def _listing(*args, **kwargs):
            item = ProcessableItem(canonical_path="/media/a.mkv", server_id="plex-a")
            return [(MagicMock(), item)], [("Other", "ConnectionError: refused")]

        with (
            patch(f"{MODULE}._enumerate_items_for_servers", side_effect=_listing),
            patch(f"{MODULE}._dispatch_processable_items", return_value={}),
        ):
            result = _run(_config(), [PLEX])

        assert result["warning"].startswith("Couldn't list items on 1 server(s)")
        assert "error" not in result

    @pytest.mark.parametrize("recently_added", [False, True], ids=["full-scan", "recently-added"])
    def test_one_server_down_and_nothing_new_on_the_others_is_a_warning(self, recently_added):
        overrides = {"recently_added_since": datetime.now(UTC)} if recently_added else {}
        other = {**PLEX, "id": "plex-2", "name": "Other"}

        with patch(
            f"{MODULE}._enumerate_items_for_servers", return_value=([], [("Other", "ConnectionError: refused")])
        ):
            result = _run(_config(**overrides), [PLEX, other])

        assert "Couldn't list items on 1 server(s) (Other)" in result["warning"]
        assert "error" not in result


def _dispatcher(failed_paths=()):
    """A shared dispatcher whose jobs finish at once."""
    dispatcher = MagicMock()
    tracker = dispatcher.submit_items.return_value
    tracker.completed = 1
    tracker.get_result.return_value = {
        "completed": 1,
        "failed": len(failed_paths),
        "failed_paths": list(failed_paths),
        "cancelled": False,
        "outcome": {},
    }
    return dispatcher


class TestEveryDispatchGetsTheJobsCallbacks:
    @pytest.mark.parametrize(
        ("overrides", "servers", "items", "library"),
        [
            ({}, [PLEX, {**PLEX, "id": "plex-2"}], "scan", "All libraries"),
            ({"recently_added_since": orchestrator._utcnow()}, [PLEX], "recent", "Recently added"),
            ({"webhook_paths": ["/media/Movies/a.mkv"]}, [PLEX], None, "Webhook Targets"),
        ],
        ids=["full-scan", "recently-added", "webhook"],
    )
    def test_the_per_file_callback_and_library_name_reach_the_dispatcher(self, overrides, servers, items, library):
        listed = [(None, ProcessableItem("/media/Movies/a.mkv", "plex-1"))]
        on_item_complete = MagicMock()
        dispatcher = _dispatcher()
        with (
            patch("media_preview_generator.jobs.dispatcher.get_or_create_dispatcher", return_value=dispatcher),
            patch(f"{MODULE}._enumerate_items_for_servers", return_value=(listed, [])),
        ):
            _run(_config(**overrides), servers, item_complete_callback=on_item_complete)

        submitted = dispatcher.submit_items.call_args.kwargs
        assert submitted["callbacks"]["on_item_complete"] is on_item_complete
        assert submitted["library_name"] == library


def test_a_parked_webhook_job_resumes_with_its_webhook_resolution():
    """What the dispatch saves for parking is what the resumed run reads its unresolved and failed paths from."""
    config = _config(webhook_paths=["/media/Movies/a.mkv", "/elsewhere/b.mkv"])
    dispatcher = _dispatcher()
    with (
        patch("media_preview_generator.jobs.dispatcher.get_or_create_dispatcher", return_value=dispatcher),
    ):
        _run(config, [PLEX])
    saved_context = dict(dispatcher.submit_items.call_args.kwargs["continuation_context"])

    resumed = _dispatcher(failed_paths=["/media/Movies/a.mkv"])
    with (
        patch("media_preview_generator.jobs.dispatcher.get_or_create_dispatcher", return_value=resumed),
        patch(f"{MODULE}.checkpoint_items", return_value=[ProcessableItem("/media/Movies/a.mkv", "")]),
    ):
        result = _run(config, [PLEX], continuation={"context": saved_context, "state": {}})

    assert result["webhook_resolution"]["unresolved_paths"] == ["/elsewhere/b.mkv"]
    assert result["webhook_resolution"]["failed_paths"] == ["/media/Movies/a.mkv"]
    assert resumed.submit_items.call_args.kwargs["library_name"] == "Webhook Targets"
