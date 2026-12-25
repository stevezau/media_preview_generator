"""A webhook job with no ``webhook_paths`` is refused, never run as a full library scan.

One episode's webhook must not turn into a scan of every library under that webhook's job.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

from media_preview_generator.jobs.orchestrator import _classify_processing_mode, run_processing


class TestClassifyProcessingMode:
    """Pin the branch decision at ``run_processing``'s mode-select line."""

    def test_webhook_paths_present_returns_webhook_mode(self):
        config = SimpleNamespace(webhook_paths=["/tv/x.mkv"], webhook_source="sonarr")
        assert _classify_processing_mode(config) == "webhook_paths"

    def test_neither_field_returns_full_scan(self):
        """No webhook markers and no paths → legitimate full library scan."""
        config = SimpleNamespace(webhook_paths=None, webhook_source=None)
        assert _classify_processing_mode(config) == "full_scan"

    def test_webhook_source_but_no_paths_returns_refuse(self):
        """A webhook job without paths is refused: it must not silently become a full scan."""
        config = SimpleNamespace(webhook_paths=None, webhook_source="sonarr")
        assert _classify_processing_mode(config) == "refuse_malformed_webhook"

    def test_webhook_source_with_empty_list_returns_refuse(self):
        """Empty-list webhook_paths (falsy) is treated the same as None."""
        config = SimpleNamespace(webhook_paths=[], webhook_source="sonarr")
        assert _classify_processing_mode(config) == "refuse_malformed_webhook"

    def test_missing_attributes_fall_back_to_full_scan(self):
        """Scheduled and manual jobs carry neither attribute, so they run a full scan."""
        config = SimpleNamespace()
        assert _classify_processing_mode(config) == "full_scan"


class TestRunProcessingRefusesMalformedWebhook:
    """Integration: ``run_processing`` itself must refuse early — BEFORE
    reaching ``_run_full_scan_multi_server``."""

    def _malformed_config(self, tmp_path):
        """Webhook-origin job with no paths — the exact shape a
        revived job had.
        """
        return SimpleNamespace(
            webhook_paths=None,
            webhook_source="sonarr",
            server_id_filter=None,
            plex_url="",
            plex_token="",
            plex_library_ids=None,
            gpu_threads=0,
            cpu_threads=1,
            working_tmp_folder=str(tmp_path / "work"),
        )

    def test_refuses_before_the_full_scan(self, tmp_path, loguru_caplog):
        """A malformed webhook job never reaches ``_run_full_scan_multi_server``, and an ERROR line says why its
        files were not processed.
        """
        config = self._malformed_config(tmp_path)
        with (
            patch("media_preview_generator.jobs.orchestrator._run_full_scan_multi_server") as mock_multi,
            patch("media_preview_generator.jobs.orchestrator._run_webhook_paths_phase") as mock_webhook,
        ):
            result = run_processing(config, selected_gpus=[])

        # Webhook-origin job with no paths must NOT trigger
        # _run_full_scan_multi_server, which would scan every library under the webhook's job.
        mock_multi.assert_not_called()
        mock_webhook.assert_not_called()
        assert result is not None
        assert result.get("error") == "webhook_paths_missing", result
        # Operator-facing log: removing this line means operators see a
        # silently-failing webhook job in the UI with no explanation.
        logged = " ".join(r.msg for r in loguru_caplog.records)
        assert "Refusing to run job as full library scan" in logged, logged
        assert "came from a webhook" in logged, logged
        # Pin that the SUT actually interpolates the source it received,
        # not a hard-coded literal or None. Without this, a refactor that
        # drops the ``getattr(config, "webhook_source", ...)`` call would
        # leave the test passing while operators lose the source attribution.
        assert "'sonarr'" in logged, logged

    def test_legitimate_full_scan_still_runs(self, tmp_path):
        """Control: a non-webhook job (no webhook_source) with no paths
        is a legitimate full scan and must still proceed."""
        config = SimpleNamespace(
            webhook_paths=None,
            webhook_source=None,
            server_id_filter=None,
            plex_url="",
            plex_token="",
            plex_library_ids=None,
            gpu_threads=0,
            cpu_threads=1,
            working_tmp_folder=str(tmp_path / "work"),
        )
        with (
            patch(
                "media_preview_generator.jobs.orchestrator._run_full_scan_multi_server",
                return_value={"generated": 0},
            ) as mock_multi,
            patch("media_preview_generator.web.settings_manager.get_settings_manager") as settings,
        ):
            settings.return_value.get.return_value = [{"id": "jf-1", "type": "jellyfin"}]
            result = run_processing(config, selected_gpus=[])

        # The full scan ran: the refusal branch did NOT fire.
        mock_multi.assert_called_once()
        assert result.get("error") != "webhook_paths_missing"


def test_paths_that_were_all_refused_are_not_logged_as_retried(loguru_caplog):
    from types import SimpleNamespace

    from media_preview_generator.jobs.orchestrator import _log_webhook_owning_servers

    server = SimpleNamespace(id="p1", name="Plex", enabled=True)

    _log_webhook_owning_servers(SimpleNamespace(server_id_filter=None), [server], [])

    assert "webhook path" not in loguru_caplog.text
