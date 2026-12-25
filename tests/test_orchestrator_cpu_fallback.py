"""When the GPU can't process a file, a full scan retries it on the CPU (``gpu=None``).

If that fails too, the file is marked failed and the scan goes on.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.jobs.orchestrator import _run_full_scan_multi_server
from media_preview_generator.processing.failures import ProcessingResult
from media_preview_generator.processing.ffmpeg_exits import CodecNotSupportedError
from media_preview_generator.processing.publish_results import MultiServerStatus
from media_preview_generator.processing.types import ProcessableItem
from media_preview_generator.servers.base import ServerConfig, ServerType


def _config(tmp_path, cpu_threads: int = 1, gpu_threads: int = 1):
    # gpu_threads defaults to 1 because these tests pass a GPU in
    # selected_gpus and exercise the GPU→CPU fallback. The unified dispatcher
    # sizes GPU workers from config.gpu_threads (like the existing
    # _create_worker_pool), so the count must match the GPU passed — in
    # production config.gpu_threads and selected_gpus derive from the same
    # gpu_config, so they're always consistent.
    return SimpleNamespace(
        gpu_threads=gpu_threads,
        cpu_threads=cpu_threads,
        scan_workers=0,
        working_tmp_folder=str(tmp_path / "work"),
        plex_url="",
        plex_token="",
        webhook_paths=None,
        server_id_filter=None,
        regenerate_thumbnails=False,
        library_ids_by_server=None,
        retry_owed={},
        webhook_source=None,
        webhook_deleted_paths=None,
        routing_rules={},
    )


def _server_config(server_id, server_type=ServerType.JELLYFIN):
    return ServerConfig(
        id=server_id,
        type=server_type,
        name=f"Test {server_type.value}",
        enabled=True,
        url="http://test",
        auth={"access_token": "t"},
    )


def _success_result():
    """A successful per-item dispatch result with one published publisher.

    Mirrors the shape ``test_aggregates_per_publisher_outcomes_into_processing_result_counts``
    uses in ``test_full_scan_multi_server.py`` — the orchestrator folds
    per-publisher ``status.value`` into ``counts``, so a non-empty
    ``publishers`` list with ``status.value="published"`` is what surfaces
    as a ``published`` count (the success column on a multi-server scan).
    """
    return MagicMock(
        status=MultiServerStatus.PUBLISHED,
        publishers=[MagicMock(status=MagicMock(value="published"))],
    )


class TestOrchestratorCpuFallback:
    """GPU succeeds (no CPU call), GPU fails and CPU succeeds, and both fail (marked failed, scan goes on)."""

    @pytest.fixture(autouse=True)
    def gpu_group(self, monkeypatch):
        # A GPU-only group still runs codec fallback within its own slot;
        # there need not be any configured CPU group.
        group = {
            "id": "gpu",
            "name": "GPU",
            "enabled": True,
            "resource": "gpu",
            "device": "/dev/nvidia0",
            "count": 1,
            "job_types": ["previews"],
            "availability": {"mode": "always", "windows": []},
        }
        monkeypatch.setattr(
            "media_preview_generator.jobs.group_runtime.current_group_policy", lambda config=None: ([group], 0)
        )

    def _setup_one_item_dispatch(self):
        """Common scaffolding: 1 server, 1 item, mocked enumeration."""
        registry_mock = MagicMock()
        registry_mock.configs.return_value = [_server_config("srv-a", ServerType.JELLYFIN)]
        proc = MagicMock()
        proc.list_canonical_paths.return_value = iter(
            [ProcessableItem(canonical_path="/data/anime.mkv", server_id="srv-a")]
        )
        return registry_mock, proc

    def test_gpu_succeeds_does_not_invoke_cpu_fallback(self, tmp_path):
        """A normal GPU success is one generation call: the check pass is not work, and nothing reruns on the CPU."""
        registry_mock, proc = self._setup_one_item_dispatch()

        def pcp(**kwargs):
            if kwargs.get("check_only"):
                return MagicMock(status=MultiServerStatus.NEEDS_GENERATION, publishers=[])
            return _success_result()

        mock_pcp = MagicMock(side_effect=pcp)

        with (
            patch("media_preview_generator.web.settings_manager.get_settings_manager") as mock_sm,
            patch("media_preview_generator.servers.ServerRegistry") as mock_registry,
            patch("media_preview_generator.processing.get_processor_for", return_value=proc),
            patch("media_preview_generator.processing.multi_server.process_canonical_path", mock_pcp),
        ):
            mock_sm.return_value.get.return_value = [{"id": "srv-a", "type": "jellyfin", "enabled": True}]
            mock_registry.from_settings.return_value = registry_mock

            _run_full_scan_multi_server(_config(tmp_path), selected_gpus=[("NVIDIA", "/dev/nvidia0", {})])

        # Exactly one GENERATION call (the GPU attempt). The scan-phase
        # check_only call(s) don't count as work and must not trigger a
        # CPU fallback.
        gen_calls = [c for c in mock_pcp.call_args_list if not c.kwargs.get("check_only")]
        assert len(gen_calls) == 1, (
            f"GPU success must produce exactly one generation call (no CPU re-run), got {len(gen_calls)}"
        )
        assert gen_calls[0].kwargs["gpu"] == "NVIDIA"

    def test_gpu_codec_error_falls_back_to_cpu_with_gpu_none(self, tmp_path):
        """A GPU codec error reruns the file with ``gpu=None``, keeping the other arguments."""
        registry_mock, proc = self._setup_one_item_dispatch()

        def pcp(**kwargs):
            if kwargs.get("check_only"):
                return MagicMock(status=MultiServerStatus.NEEDS_GENERATION, publishers=[])
            if kwargs["gpu"] is not None:
                raise CodecNotSupportedError(
                    "GPU processing failed (hardware accelerator runtime error) for /data/anime.mkv"
                )
            return _success_result()

        mock_pcp = MagicMock(side_effect=pcp)

        with (
            patch("media_preview_generator.web.settings_manager.get_settings_manager") as mock_sm,
            patch("media_preview_generator.servers.ServerRegistry") as mock_registry,
            patch("media_preview_generator.processing.get_processor_for", return_value=proc),
            patch("media_preview_generator.processing.multi_server.process_canonical_path", mock_pcp),
        ):
            mock_sm.return_value.get.return_value = [{"id": "srv-a", "type": "jellyfin", "enabled": True}]
            mock_registry.from_settings.return_value = registry_mock

            counts = _run_full_scan_multi_server(_config(tmp_path), selected_gpus=[("NVIDIA", "/dev/nvidia0", {})])

        # Two GENERATION calls: GPU attempt (raises) + CPU fallback. The
        # check_only scan pass is separate and must not be counted as a
        # generation attempt.
        gen_calls = [c for c in mock_pcp.call_args_list if not c.kwargs.get("check_only")]
        assert len(gen_calls) == 2, (
            f"GPU CodecNotSupportedError must trigger one CPU retry (2 generation calls), got {len(gen_calls)}"
        )

        # First generation call: GPU attempt — must include the GPU type/device.
        first_kwargs = gen_calls[0].kwargs
        assert first_kwargs["gpu"] == "NVIDIA", (
            f"first gen call gpu kwarg should be 'NVIDIA', got {first_kwargs['gpu']!r}"
        )
        assert first_kwargs["gpu_device_path"] == "/dev/nvidia0"

        # Second generation call: CPU fallback — must explicitly pass
        # gpu=None / gpu_device_path=None, or FFmpeg
        # would run on the same GPU again.
        second_kwargs = gen_calls[1].kwargs
        assert second_kwargs["gpu"] is None, (
            f"CPU fallback call must pass gpu=None to disable hardware acceleration; got {second_kwargs['gpu']!r}"
        )
        assert second_kwargs["gpu_device_path"] is None, (
            f"CPU fallback call must pass gpu_device_path=None; got {second_kwargs['gpu_device_path']!r}"
        )

        # Other kwargs preserved across the retry — same canonical_path,
        # same server_id_filter, same regenerate flag.
        assert second_kwargs["canonical_path"] == first_kwargs["canonical_path"]
        assert second_kwargs["server_id_filter"] == first_kwargs["server_id_filter"]
        assert second_kwargs["regenerate"] == first_kwargs["regenerate"]

        # The CPU run succeeded, so the file counts as generated.
        assert counts.get(ProcessingResult.FAILED.value, 0) == 0, (
            f"successful CPU fallback must NOT be counted as failed; counts={counts}"
        )
        assert counts.get("generated", 0) == 1, (
            f"successful CPU fallback must surface as a generated item; counts={counts}"
        )

    def test_cpu_fallback_failure_is_marked_failed_and_does_not_propagate(self, tmp_path):
        """A file that fails on the GPU and the CPU is counted failed, and the next file is still processed."""
        registry_mock, proc = self._setup_one_item_dispatch()
        proc.list_canonical_paths.return_value = iter(
            [
                ProcessableItem(canonical_path="/data/a.mkv", server_id="srv-a"),
                ProcessableItem(canonical_path="/data/b.mkv", server_id="srv-a"),
            ]
        )

        # a.mkv fails on the GPU and again on the CPU; b.mkv succeeds on the GPU.
        cpu_failure = RuntimeError("CPU also failed: out of memory")

        def pcp_side_effect(**kwargs):
            if kwargs.get("check_only"):
                return MagicMock(status=MultiServerStatus.NEEDS_GENERATION, publishers=[])
            if kwargs["canonical_path"] == "/data/a.mkv":
                if kwargs["gpu"] is not None:
                    raise CodecNotSupportedError("GPU processing failed for /data/a.mkv")
                # CPU fallback for /data/a.mkv also fails
                raise cpu_failure
            # /data/b.mkv on GPU: success
            return _success_result()

        mock_pcp = MagicMock(side_effect=pcp_side_effect)

        with (
            patch("media_preview_generator.web.settings_manager.get_settings_manager") as mock_sm,
            patch("media_preview_generator.servers.ServerRegistry") as mock_registry,
            patch("media_preview_generator.processing.get_processor_for", return_value=proc),
            patch("media_preview_generator.processing.multi_server.process_canonical_path", mock_pcp),
        ):
            mock_sm.return_value.get.return_value = [{"id": "srv-a", "type": "jellyfin", "enabled": True}]
            mock_registry.from_settings.return_value = registry_mock

            counts = _run_full_scan_multi_server(_config(tmp_path), selected_gpus=[("NVIDIA", "/dev/nvidia0", {})])

        # Generation calls only (ignore the check_only scan pass):
        #   a.mkv GPU (raises CodecError) + a.mkv CPU (raises RuntimeError)
        #   + b.mkv GPU (succeeds) = 3 generation calls.
        gen_calls = [c for c in mock_pcp.call_args_list if not c.kwargs.get("check_only")]
        assert len(gen_calls) == 3, (
            f"expected GPU-attempt + CPU-fallback for a.mkv plus GPU for b.mkv (3 generation calls), "
            f"got {len(gen_calls)}"
        )

        assert counts["failed"] == 1
        assert counts["generated"] == 1

        a_cpu_call = [c for c in gen_calls if c.kwargs["canonical_path"] == "/data/a.mkv"][1]
        assert a_cpu_call.kwargs["gpu"] is None
        assert a_cpu_call.kwargs["gpu_device_path"] is None

        # b.mkv must have been processed despite a.mkv failing on both attempts.
        b_gen_calls = [c for c in gen_calls if c.kwargs.get("canonical_path") == "/data/b.mkv"]
        assert len(b_gen_calls) == 1, (
            "/data/b.mkv must still get its turn even when /data/a.mkv exhausted both GPU and CPU attempts"
        )
