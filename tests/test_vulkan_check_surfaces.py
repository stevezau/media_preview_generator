"""Where the Vulkan check shows up (issue #408): the bell card, the GPU list API, the diagnostic bundle."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.gpu import _reset_vulkan_device_cache
from media_preview_generator.gpu import vulkan_check as vc
from media_preview_generator.gpu.vulkan_probe import VulkanProbeResult
from media_preview_generator.gpu.vulkan_probe import _probe_vulkan_device as real_probe_vulkan_device
from media_preview_generator.web.routes._helpers import _gpu_cache

# The real function: the autouse fixture below stubs the module's own name for every test.
from media_preview_generator.web.routes.api_vulkan import (
    _cpu_preview_workers_configured as _REAL_CPU_PREVIEW_WORKERS_CONFIGURED,
)
from tests.vulkan_diag import nvidia_diagnosis

SOFTWARE_DEVICE = "llvmpipe (LLVM 18.1.3, 256 bits) (software) (0x0)"
SOFTWARE = VulkanProbeResult(device=SOFTWARE_DEVICE, is_software=True)
INTEL = {"type": "INTEL", "name": "Intel UHD Graphics 600", "device": "/dev/dri/renderD128", "status": "ok"}
AMD = {"type": "AMD", "name": "AMD Radeon RX 6600", "device": "/dev/dri/renderD129", "status": "ok"}
NVIDIA = {"type": "NVIDIA", "name": "RTX 3060", "device": "cuda:0", "status": "ok"}
APPLE = {"type": "APPLE", "name": "Apple M2", "device": "videotoolbox", "status": "ok"}

OLD_KERNEL = vc.VulkanCheck(
    False,
    "kernel_too_old",
    "The host's Linux kernel is too old",
    "The host runs Linux 4.4.302+. Intel's Vulkan driver needs softpin (Linux 4.5 or newer).",
    "Nothing in the container can add it. A host OS update with a newer kernel fixes it; until then credits are "
    "read on the CPU.",
)
NO_NODE = vc.VulkanCheck(
    False,
    "no_render_node",
    "/dev/dri isn't passed into the container",
    "/dev/dri/renderD129 doesn't exist inside the container.",
    "Add --device /dev/dri:/dev/dri, then restart.",
)
NVIDIA_NO_CAPS = vc.VulkanCheck(False, "nvidia_no_graphics_cap", "No NVIDIA Vulkan driver", "why", "fix")
READY = vc.VulkanCheck(True, "ready", "Vulkan ready", "Intel(R) Graphics", "")
DIAG = nvidia_diagnosis(
    nvidia_capabilities_has_graphics=False,
    nvidia_icd_json_path=None,
    libnvidia_glvkspirv_found=False,
    libegl_nvidia_found=False,
    nvidia_driver_version="570.1",
)


SHARED_FLASK_APP = True


@pytest.fixture(autouse=True)
def _software_vulkan(monkeypatch):
    from media_preview_generator.gpu import vulkan_probe
    from media_preview_generator.web.routes import api_vulkan

    api_vulkan._loader_rejected_logged = False
    _reset_vulkan_device_cache()
    # Stand-ins for the two modules' own ``glob`` names, so neither looks at this machine's devices or drivers. Set
    # with monkeypatch because some tests replace them again: one undo stack puts the real module back last.
    no_files = SimpleNamespace(glob=lambda pattern: [])
    monkeypatch.setattr(api_vulkan, "glob", no_files)
    monkeypatch.setattr(vulkan_probe, "glob", no_files)
    with (
        patch("media_preview_generator.gpu.vulkan_probe._probe_vulkan_device", return_value=SOFTWARE_DEVICE),
        patch("media_preview_generator.web.routes.api_vulkan._diagnose_vulkan_environment", return_value=DIAG),
        # A default install has one CPU worker that makes previews.
        patch("media_preview_generator.web.routes.api_vulkan._cpu_preview_workers_configured", return_value=True),
    ):
        yield
    _reset_vulkan_device_cache()
    _gpu_cache["result"] = None


_NIGHTS = {"mode": "scheduled", "windows": [{"days": [0, 1, 2, 3, 4, 5, 6], "start": "23:00", "end": "07:00"}]}


def _group(resource, device, count, job_types, *, gid=None, enabled=True, availability=None):
    """One saved worker group with one member, as Settings → Workers saves it."""
    return {
        "id": gid or f"{resource}-a",
        "name": f"{resource} group",
        "enabled": enabled,
        "resource": resource,
        "device": device,
        "count": count,
        "job_types": job_types,
        "availability": availability or {"mode": "always", "windows": []},
    }


@pytest.fixture
def tonemap_cuda(monkeypatch):
    """This FFmpeg has tonemap_cuda with apply_dovi, so NVIDIA tone-maps Dolby Vision Profile 5 without Vulkan."""
    from media_preview_generator.gpu import ffmpeg_capabilities

    monkeypatch.setattr(ffmpeg_capabilities, "_TONEMAP_CUDA_DOVI", True)


@pytest.fixture
def no_cpu_workers(monkeypatch):
    """No CPU worker makes previews, so only a GPU worker's CPU retry could tone-map Dolby Vision Profile 5 on the CPU."""
    from media_preview_generator.web.routes import api_vulkan

    monkeypatch.setattr(api_vulkan, "_cpu_preview_workers_configured", lambda: False)


def _card(monkeypatch, gpus, checks):
    from media_preview_generator.web.notifications import _build_vulkan_software_fallback_notification

    _gpu_cache["result"] = gpus
    monkeypatch.setattr(vc, "get_vulkan_checks", lambda g, diag=None: checks)
    return _build_vulkan_software_fallback_notification()


class TestBellCard:
    def test_one_gpu_names_the_gpu_and_the_cause_with_the_approved_sections(self, monkeypatch):
        card = _card(monkeypatch, [INTEL], [OLD_KERNEL])
        assert card["title"] == "Intel UHD Graphics 600 can't use Vulkan: the host's Linux kernel is too old"
        body = card["body_html"]
        assert body.index("What this means") < body.index("<strong>Why</strong>") < body.index("What to do")
        assert "Credits text is read on the CPU: just as accurate, slower." in body
        # An Intel GPU tone-maps Profile 5 with OpenCL, so only the CPU's previews are tinted.
        assert "Dolby Vision Profile 5 previews made on the CPU get a green and purple tint." in body
        assert "Previews and Intro &amp; Credits still use the GPU." in body
        assert "Intel&#39;s Vulkan driver needs softpin (Linux 4.5 or newer)." in body
        assert "Nothing, if the CPU keeps up. A host OS update with a newer kernel fixes it." in body
        assert "Nothing in the container can add it" not in body

    def test_keeps_the_id_source_and_the_diagnostic_bundle_button_hook(self, monkeypatch):
        card = _card(monkeypatch, [INTEL], [OLD_KERNEL])
        assert (card["id"], card["source"], card["severity"]) == ("vulkan_software_fallback", "vulkan_probe", "warning")
        assert card["device"] == SOFTWARE_DEVICE
        assert card["action"] == {"href": "/settings#section-processing", "label": "Open GPU check"}

    def test_the_fix_is_what_to_do_for_other_causes(self, monkeypatch):
        card = _card(monkeypatch, [AMD], [NO_NODE])
        assert card["title"] == "AMD Radeon RX 6600 can't use Vulkan: /dev/dri isn't passed into the container"
        assert "Add --device /dev/dri:/dev/dri, then restart." in card["body_html"]

    def test_several_gpus_say_how_many_and_label_each_reason(self, monkeypatch):
        card = _card(monkeypatch, [INTEL, AMD], [OLD_KERNEL, NO_NODE])
        assert card["title"] == "Vulkan isn't working on 2 GPUs"
        assert "<strong>Intel UHD Graphics 600:</strong>" in card["body_html"]
        assert "<strong>AMD Radeon RX 6600:</strong>" in card["body_html"]

    def test_only_failing_gpus_count(self, monkeypatch):
        card = _card(monkeypatch, [INTEL, AMD], [READY, NO_NODE])
        assert card["title"].startswith("AMD Radeon RX 6600 can't use Vulkan")

    def test_credits_bullet_only_for_webgpu_vendors(self, monkeypatch):
        card = _card(monkeypatch, [APPLE], [NO_NODE])
        assert "Credits text" not in card["body_html"]
        assert "green and purple tint" in card["body_html"]

    def test_nvidia_keeps_its_detailed_html(self, monkeypatch):
        card = _card(monkeypatch, [NVIDIA], [NVIDIA_NO_CAPS])
        assert card["title"] == "RTX 3060 can't use Vulkan: no NVIDIA Vulkan driver"
        assert "NVIDIA_DRIVER_CAPABILITIES=compute,video,utility" in card["body_html"]
        assert "What to do" not in card["body_html"]

    def test_gpu_name_and_text_are_escaped(self, monkeypatch):
        evil = dict(INTEL, name="<img src=x onerror=alert(1)>")
        check = vc.VulkanCheck(False, "driver_refused", "T", "<script>x</script>", "<b>fix</b>")
        body = _card(monkeypatch, [evil, AMD], [check, check])["body_html"]
        assert "<script>" not in body and "<img" not in body and "<b>fix" not in body
        assert "&lt;script&gt;" in body

    def test_without_a_known_failure_the_general_dolby_vision_card_stays(self, monkeypatch):
        card = _card(monkeypatch, [APPLE], [None])
        assert card["title"] == "Dolby Vision Profile 5 previews will have the wrong colors"
        assert "action" not in card

    def test_no_card_when_every_gpu_is_nvidia_on_tonemap_cuda(self, monkeypatch, tonemap_cuda, no_cpu_workers):
        assert _card(monkeypatch, [NVIDIA], [NVIDIA_NO_CAPS]) is None
        assert _card(monkeypatch, [NVIDIA, dict(NVIDIA, device="cuda:1")], [NVIDIA_NO_CAPS, None]) is None

    def test_no_card_when_only_nvidia_on_tonemap_cuda_lacks_vulkan(self, monkeypatch, tonemap_cuda, no_cpu_workers):
        assert _card(monkeypatch, [NVIDIA, INTEL], [NVIDIA_NO_CAPS, READY]) is None

    def test_a_cpu_worker_keeps_the_card_for_nvidia_on_tonemap_cuda_and_names_the_cpu(self, monkeypatch, tonemap_cuda):
        # The NVIDIA GPU tone-maps Profile 5 with CUDA, but Profile 5 previews made on the CPU still get the tint.
        card = _card(monkeypatch, [NVIDIA], [NVIDIA_NO_CAPS])
        assert card["title"] == "RTX 3060 can't use Vulkan: no NVIDIA Vulkan driver"
        assert "Dolby Vision Profile 5 previews made on the CPU get a green and purple tint." in card["body_html"]
        assert "NVIDIA_DRIVER_CAPABILITIES=compute,video,utility" in card["body_html"]

    def test_a_cpu_worker_keeps_the_card_when_only_nvidia_on_tonemap_cuda_lacks_vulkan(self, monkeypatch, tonemap_cuda):
        card = _card(monkeypatch, [NVIDIA, INTEL], [NVIDIA_NO_CAPS, READY])
        assert card["title"] == "RTX 3060 can't use Vulkan: no NVIDIA Vulkan driver"
        assert "Dolby Vision Profile 5 previews made on the CPU get a green and purple tint." in card["body_html"]

    def test_a_failing_gpu_that_needs_vulkan_keeps_the_general_tint_bullet(self, monkeypatch, tonemap_cuda):
        card = _card(monkeypatch, [NVIDIA, AMD], [NVIDIA_NO_CAPS, NO_NODE])
        assert "Dolby Vision Profile 5 previews get a green and purple tint." in card["body_html"]
        assert "made on the CPU" not in card["body_html"]

    def test_no_card_when_an_intel_gpu_is_the_only_one_without_vulkan(self, monkeypatch, no_cpu_workers):
        assert _card(monkeypatch, [INTEL], [OLD_KERNEL]) is None

    def test_nvidia_without_tonemap_cuda_keeps_the_card(self, monkeypatch):
        card = _card(monkeypatch, [NVIDIA], [NVIDIA_NO_CAPS])
        assert card["title"] == "RTX 3060 can't use Vulkan: no NVIDIA Vulkan driver"

    @pytest.mark.parametrize(
        ("gpu", "check", "made_on"),
        [(INTEL, OLD_KERNEL, " made on the CPU"), (AMD, NO_NODE, "")],
        ids=["intel", "amd"],
    )
    def test_a_cpu_worker_keeps_the_card_beside_nvidia_on_tonemap_cuda(
        self, monkeypatch, tonemap_cuda, gpu, check, made_on
    ):
        card = _card(monkeypatch, [NVIDIA, gpu], [NVIDIA_NO_CAPS, check])
        assert card["title"] == "Vulkan isn't working on 2 GPUs"
        assert f"Dolby Vision Profile 5 previews{made_on} get a green and purple tint." in card["body_html"]

    def test_general_card_stays_for_a_cpu_only_host_with_tonemap_cuda(self, monkeypatch, tonemap_cuda):
        card = _card(monkeypatch, [], [])
        assert card["title"] == "Dolby Vision Profile 5 previews will have the wrong colors"

    def test_no_card_when_vulkan_is_fine(self, monkeypatch):
        from media_preview_generator.web.notifications import _build_vulkan_software_fallback_notification

        with patch("media_preview_generator.gpu.vulkan_probe._probe_vulkan_device", return_value="Intel(R) Graphics"):
            _reset_vulkan_device_cache()
            assert _build_vulkan_software_fallback_notification() is None


class TestDolbyVisionWarningWithCpuWorkers:
    """``_get_vulkan_info`` on an NVIDIA-only host whose FFmpeg has tonemap_cuda, by whether a CPU worker makes
    previews."""

    @staticmethod
    def _info(gpus):
        from media_preview_generator.web.routes.api_vulkan import _get_vulkan_info

        _gpu_cache["result"] = gpus
        return _get_vulkan_info()

    def test_no_warning_without_cpu_workers(self, tonemap_cuda, no_cpu_workers):
        assert "warning" not in self._info([NVIDIA])

    def test_a_cpu_worker_keeps_the_warning_and_it_names_the_cpu(self, tonemap_cuda):
        warning = self._info([NVIDIA])["warning"]
        assert "Dolby Vision Profile 5 previews made on the CPU come out with a green and purple tint." in warning
        assert "Your GPU tone maps them without Vulkan." in warning
        assert "Dolby Vision Profile 5 previews need the GPU to tone map them" not in warning
        # The fix for the missing Vulkan driver is still given.
        assert "NVIDIA_DRIVER_CAPABILITIES=compute,video,utility" in warning

    def test_nvidia_without_tonemap_cuda_keeps_the_general_warning(self, no_cpu_workers):
        warning = self._info([NVIDIA])["warning"]
        assert "Dolby Vision Profile 5 previews need the GPU to tone map them" in warning
        assert "made on the CPU" not in warning

    def test_a_gpu_that_needs_vulkan_keeps_the_general_warning(self, tonemap_cuda, no_cpu_workers):
        warning = self._info([NVIDIA, AMD])["warning"]
        assert "Dolby Vision Profile 5 previews need the GPU to tone map them" in warning

    def test_no_warning_for_intel_and_nvidia_on_cuda_without_cpu_workers(self, tonemap_cuda, no_cpu_workers):
        assert "warning" not in self._info([NVIDIA, INTEL])

    def test_an_intel_gpu_without_a_render_node_needs_vulkan(self, no_cpu_workers):
        assert "warning" in self._info([dict(INTEL, device="qsv")])

    @pytest.mark.parametrize(
        ("groups", "expected"),
        [
            ([_group("cpu", None, 2, ["previews"])], True),
            ([_group("cpu", None, 1, ["previews", "loudness"], availability=_NIGHTS)], True),
            ([_group("cpu", None, 2, ["loudness"])], False),
            ([_group("cpu", None, 2, ["intro_credits"])], False),
            ([_group("cpu", None, 2, ["previews"], enabled=False)], False),
            ([_group("gpu", "cuda:0", 2, ["previews"])], False),
            ([_group("gpu", "cuda:0", 2, ["previews"]), _group("cpu", None, 1, ["loudness"], gid="cpu-b")], False),
            ([], False),
        ],
        ids=[
            "cpu_previews",
            "cpu_previews_at_night",
            "cpu_loudness_only",
            "cpu_intro_credits_only",
            "cpu_previews_disabled",
            "gpu_only",
            "gpu_previews_and_cpu_loudness",
            "no_groups",
        ],
    )
    def test_counts_only_cpu_workers_that_make_previews(self, tmp_path, groups, expected):
        from media_preview_generator.web.settings_manager import SettingsManager

        settings = SettingsManager(str(tmp_path))
        settings.update_worker_groups(groups, expected_revision=0)
        with patch("media_preview_generator.web.settings_manager.get_settings_manager", return_value=settings):
            assert _REAL_CPU_PREVIEW_WORKERS_CONFIGURED() is expected

    @pytest.mark.parametrize(
        ("saved_rules", "gpu_runs", "expected"),
        [
            ({}, True, False),
            ({"dolby_vision": True}, True, False),
            ({"dolby_vision": True}, False, True),
            ({"dolby_vision": True}, None, True),
            ({"dolby_vision": False}, True, True),
        ],
        ids=["rule_on_by_default", "rule_on", "rule_on_gpu_not_running", "rule_on_no_pool", "rule_off"],
    )
    def test_cpu_workers_dont_count_while_dolby_vision_waits_for_a_running_gpu(
        self, tmp_path, saved_rules, gpu_runs, expected
    ):
        """A GPU group that isn't running now (outside its hours, GPU not detected) leaves Profile 5 to the CPU."""
        from media_preview_generator.web.settings_manager import SettingsManager

        settings = SettingsManager(str(tmp_path))
        groups = [_group("gpu", "cuda:0", 1, ["previews"]), _group("cpu", None, 2, ["previews"], gid="cpu-b")]
        settings.update_worker_groups(groups, expected_revision=0)
        settings.set("routing_rules", saved_rules)
        pool = None if gpu_runs is None else MagicMock(**{"runs_kind_on_other_gpu.return_value": gpu_runs})
        with (
            patch("media_preview_generator.web.settings_manager.get_settings_manager", return_value=settings),
            patch("media_preview_generator.web.routes.api_jobs._get_shared_worker_pool", return_value=pool),
        ):
            assert _REAL_CPU_PREVIEW_WORKERS_CONFIGURED() is expected
        if pool is not None and saved_rules.get("dolby_vision", True):
            pool.runs_kind_on_other_gpu.assert_called_once_with("previews", ())

    def test_assumes_one_when_settings_cant_be_read(self):
        with patch(
            "media_preview_generator.web.settings_manager.get_settings_manager", side_effect=RuntimeError("no settings")
        ):
            assert _REAL_CPU_PREVIEW_WORKERS_CONFIGURED() is True


class TestGpuListApi:
    def test_status_adds_vulkan_to_each_gpu_and_leaves_the_cache_alone(self, client, auth_headers, monkeypatch):
        from media_preview_generator.web.routes import api_vulkan

        _gpu_cache["result"] = [INTEL, AMD]
        monkeypatch.setattr(api_vulkan, "get_vulkan_checks", lambda gpus, diag=None: [OLD_KERNEL, None])
        gpus = client.get("/api/system/status", headers=auth_headers).get_json()["gpus"]
        assert gpus[0]["vulkan"]["cause"] == "kernel_too_old"
        assert gpus[0]["vulkan"]["fix"] == OLD_KERNEL.fix
        assert gpus[1]["vulkan"] is None
        assert all("vulkan" not in gpu for gpu in _gpu_cache["result"])

    @pytest.mark.parametrize("has_filter", [True, False], ids=["tonemap_cuda", "no_tonemap_cuda"])
    def test_vulkan_says_whether_the_gpu_tone_maps_dolby_vision_with_cuda(
        self, client, auth_headers, monkeypatch, has_filter
    ):
        from media_preview_generator.gpu import ffmpeg_capabilities
        from media_preview_generator.web.routes import api_vulkan

        monkeypatch.setattr(ffmpeg_capabilities, "_TONEMAP_CUDA_DOVI", has_filter)
        _gpu_cache["result"] = [NVIDIA, INTEL]
        monkeypatch.setattr(api_vulkan, "get_vulkan_checks", lambda gpus, diag=None: [NVIDIA_NO_CAPS, OLD_KERNEL])
        gpus = client.get("/api/system/status", headers=auth_headers).get_json()["gpus"]
        assert gpus[0]["vulkan"]["dv5_uses_cuda"] is has_filter
        assert gpus[1]["vulkan"]["dv5_uses_cuda"] is False

    def test_rescan_clears_the_check_cache_and_includes_vulkan(self, client, auth_headers, monkeypatch):
        from media_preview_generator.web.routes import api_vulkan

        monkeypatch.setattr(api_vulkan, "get_vulkan_checks", lambda gpus, diag=None: [READY] * len(gpus))
        cleared = []
        monkeypatch.setattr(vc, "clear_vulkan_check_cache", lambda: cleared.append(1))
        with patch(
            "media_preview_generator.gpu.detect.detect_all_gpus",
            return_value=[("INTEL", "/dev/dri/renderD128", {"name": "Arc"})],
        ):
            gpus = client.post("/api/system/rescan-gpus", headers=auth_headers).get_json()["gpus"]
        assert cleared
        assert gpus[0]["vulkan"]["ok"] is True

    def test_a_failing_check_leaves_the_gpu_list_without_vulkan(self, client, auth_headers, monkeypatch):
        from media_preview_generator.web.routes import api_vulkan

        def boom(gpus, diag=None):
            raise RuntimeError("probe broke")

        _gpu_cache["result"] = [INTEL]
        monkeypatch.setattr(api_vulkan, "get_vulkan_checks", boom)
        response = client.get("/api/system/status", headers=auth_headers)
        assert response.status_code == 200
        assert response.get_json()["gpus"][0]["vulkan"] is None


class TestDiagnosticBundle:
    def test_has_the_host_check_and_credits_sections(self, client, auth_headers, monkeypatch):
        from media_preview_generator.web.routes import api_vulkan

        _gpu_cache["result"] = [INTEL]
        failing = vc.VulkanCheck(
            False,
            "kernel_too_old",
            "T",
            "why text",
            "fix",
            {"node": "/dev/dri/renderD128", "driver": "i915", "opened": True, "params": {"I915_PARAM_HAS_LLC": 1}},
        )
        monkeypatch.setattr(api_vulkan, "get_vulkan_checks", lambda gpus, diag=None: [failing])
        monkeypatch.setattr(
            "media_preview_generator.markers.credits.textdet_helper.credits_text_devices",
            lambda: [{"key": "/dev/dri/renderD128", "backend": "cpu", "reason": "Vulkan reports no hardware GPU"}],
        )
        response = client.get("/api/system/vulkan/debug", headers=auth_headers)
        body = response.get_data(as_text=True)
        assert response.status_code == 200
        assert "--- Host ---" in body and "kernel release:" in body and "uid:" in body
        assert "--- Vulkan check per GPU ---" in body
        assert "cause: kernel_too_old" in body and "driver: i915" in body and "I915_PARAM_HAS_LLC: 1" in body
        assert "--- Credits text detection ---" in body
        assert "/dev/dri/renderD128: cpu (Vulkan reports no hardware GPU)" in body
        assert "a GPU that can't use Vulkan" in body.split("--- Probe result ---")[0]

    def test_a_gpu_with_no_check_says_so_and_an_idle_pool_says_nothing_ran(self, client, auth_headers, monkeypatch):
        monkeypatch.setattr("media_preview_generator.markers.credits.textdet_helper._pool", None)
        _gpu_cache["result"] = [APPLE]
        body = client.get("/api/system/vulkan/debug", headers=auth_headers).get_data(as_text=True)
        assert "(not checked" in body
        assert "  (no credits text detection has run yet)" in body

    def test_a_pool_with_a_device_lists_it(self, client, auth_headers, monkeypatch):
        _gpu_cache["result"] = [APPLE]
        monkeypatch.setattr(
            "media_preview_generator.markers.credits.textdet_helper.credits_text_devices",
            lambda: [{"key": "cuda:0", "backend": "webgpu", "reason": ""}],
        )
        body = client.get("/api/system/vulkan/debug", headers=auth_headers).get_data(as_text=True)
        assert "  cuda:0: webgpu" in body
        assert "no credits text detection has run yet" not in body

    def test_it_is_refused_without_a_login_once_setup_is_done(self, client):
        from media_preview_generator.web.settings_manager import get_settings_manager

        get_settings_manager().set("setup_complete", True)
        response = client.get("/api/system/vulkan/debug")
        assert response.status_code == 401
        assert "Authentication required" in response.get_data(as_text=True)


class TestProbeWarnings:
    def _warnings(self, run):
        from loguru import logger

        messages: list[str] = []
        sink = logger.add(lambda m: messages.append(m.record["message"]), level="WARNING")
        try:
            run()
        finally:
            logger.remove(sink)
        return messages

    def test_software_warning_points_at_gpu_device_tuning_not_settings_system(self):
        from media_preview_generator.gpu import vulkan_probe

        # Its own probe answer and mode: the cached result and node mode are process-wide, so another test's leftovers
        # would decide the warning otherwise.
        _reset_vulkan_device_cache()
        with (
            patch.object(vulkan_probe, "_probe_vulkan_device", return_value=SOFTWARE_DEVICE),
            patch.object(vulkan_probe, "is_node_mode", return_value=False),
        ):
            messages = self._warnings(vulkan_probe.get_vulkan_device_info)
        _reset_vulkan_device_cache()
        assert len(messages) == 1
        assert "Settings → Processing options → GPU device tuning" in messages[0]
        assert "Settings → System" not in messages[0]

    @pytest.mark.parametrize(("nvidia_files", "expected"), [(True, True), (False, False)])
    def test_strategy_3_only_claims_nvidia_fixes_when_an_nvidia_file_exists(self, nvidia_files, expected):
        from media_preview_generator.gpu import vulkan_probe

        found = "/x/nvidia.json" if nvidia_files else None
        _reset_vulkan_device_cache()
        with (
            patch.object(vulkan_probe, "_find_nvidia_icd_json", return_value=found),
            patch.object(vulkan_probe, "_find_nvidia_egl_vendor_json", return_value=None),
            patch.object(vulkan_probe, "_find_libegl_nvidia", return_value=None),
            patch.object(vulkan_probe, "_find_libglx_nvidia", return_value=None),
            patch.object(vulkan_probe, "_run_vulkan_probe", return_value=(None, "[Vulkan Loader] No ICDs found")),
            patch.object(vulkan_probe, "_is_hwaccel_available", return_value=True),
            # The file's autouse fixture stubs the probe; this test is about the real one.
            patch.object(vulkan_probe, "_probe_vulkan_device", real_probe_vulkan_device),
            patch.object(vulkan_probe, "is_node_mode", return_value=False),
        ):
            messages = self._warnings(vulkan_probe.get_vulkan_device_info)
        _reset_vulkan_device_cache()
        text = next(m for m in messages if "couldn't be detected" in m)
        assert ("NVIDIA-specific fixes" in text) is expected
        assert "Settings → Processing options → GPU device tuning" in text


class TestStartupWarningDolbyVisionClause:
    @pytest.mark.parametrize(
        ("gpu", "check", "has_filter", "tinted"),
        [
            (NVIDIA, NVIDIA_NO_CAPS, True, False),
            (NVIDIA, NVIDIA_NO_CAPS, False, True),
            (INTEL, OLD_KERNEL, True, True),
            (AMD, NO_NODE, True, True),
        ],
        ids=["nvidia_tonemap_cuda", "nvidia_no_tonemap_cuda", "intel", "amd"],
    )
    def test_names_the_dolby_vision_effect_per_gpu(self, monkeypatch, gpu, check, has_filter, tinted):
        from media_preview_generator.gpu import ffmpeg_capabilities

        monkeypatch.setattr(ffmpeg_capabilities, "_TONEMAP_CUDA_DOVI", has_filter)
        line = vc.startup_warning(gpu, check)
        assert ("Dolby Vision Profile 5 thumbnails get a green and purple tint" in line) is tinted
        assert ("Dolby Vision Profile 5 is tone-mapped with CUDA, without a Vulkan retry" in line) is not tinted
        assert "previews still use the GPU." in line


class TestProbeDolbyVisionEffect:
    """The probe's own log lines know the container's GPUs only from its device files."""

    @pytest.mark.parametrize(
        ("wsl2", "nvidia_node", "render_nodes", "has_filter", "uses_cuda"),
        [
            (True, False, ["/dev/dri/renderD128"], True, True),
            (False, True, [], True, True),
            (False, True, [], False, False),
            (False, True, ["/dev/dri/renderD128"], True, False),
            (False, False, ["/dev/dri/renderD128"], True, False),
            (False, False, [], True, False),
        ],
        ids=["wsl2", "nvidia_only", "nvidia_no_filter", "nvidia_and_render_node", "intel_or_amd", "no_gpu"],
    )
    def test_effect_drops_the_tint_only_for_an_nvidia_only_container_on_tonemap_cuda(
        self, monkeypatch, wsl2, nvidia_node, render_nodes, has_filter, uses_cuda
    ):
        from media_preview_generator.gpu import ffmpeg_capabilities, vulkan_probe

        monkeypatch.setattr(ffmpeg_capabilities, "_TONEMAP_CUDA_DOVI", has_filter)
        monkeypatch.setattr(vulkan_probe, "_is_wsl2", lambda: wsl2)
        # Stand-ins for the probe module's own ``os`` and ``glob`` names: patching ``os.path.exists`` or ``glob.glob``
        # themselves would change them for every module until teardown.
        monkeypatch.setattr(
            vulkan_probe,
            "os",
            SimpleNamespace(path=SimpleNamespace(exists=lambda path: nvidia_node and path == "/dev/nvidiactl")),
        )
        monkeypatch.setattr(vulkan_probe, "glob", SimpleNamespace(glob=lambda pattern: render_nodes))
        assert vulkan_probe.dv5_uses_cuda_here() is uses_cuda
        expected = vulkan_probe.DV5_NO_VULKAN_EFFECT_CUDA if uses_cuda else vulkan_probe.DV5_NO_VULKAN_EFFECT
        assert vulkan_probe.dv5_no_vulkan_effect() == expected

    @pytest.mark.parametrize("has_filter", [True, False], ids=["tonemap_cuda", "no_tonemap_cuda"])
    def test_wsl2_fix_offers_dozen_for_credits_only_when_dolby_vision_uses_cuda(self, monkeypatch, has_filter):
        from media_preview_generator.gpu import ffmpeg_capabilities, vulkan_probe

        monkeypatch.setattr(ffmpeg_capabilities, "_TONEMAP_CUDA_DOVI", has_filter)
        monkeypatch.setattr(vulkan_probe, "_is_wsl2", lambda: True)
        fix = vulkan_probe.dv5_no_vulkan_fix()
        assert "Dozen" in fix and vulkan_probe.NVIDIA_WSL2_DOCS in fix
        assert fix.startswith("To read credits text on the GPU") is has_filter
        assert fix.startswith("To fix:") is not has_filter

    def test_software_probe_warning_says_dolby_vision_uses_cuda_on_wsl2(self, monkeypatch):
        from loguru import logger

        from media_preview_generator.gpu import ffmpeg_capabilities, vulkan_probe

        monkeypatch.setattr(ffmpeg_capabilities, "_TONEMAP_CUDA_DOVI", True)
        monkeypatch.setattr(vulkan_probe, "_is_wsl2", lambda: True)
        messages: list[str] = []
        sink = logger.add(lambda m: messages.append(m.record["message"]), level="WARNING")
        _reset_vulkan_device_cache()
        try:
            with (
                patch.object(vulkan_probe, "_probe_vulkan_device", return_value=SOFTWARE_DEVICE),
                patch.object(vulkan_probe, "is_node_mode", return_value=False),
            ):
                vulkan_probe.get_vulkan_device_info()
        finally:
            logger.remove(sink)
            _reset_vulkan_device_cache()
        (warning,) = [m for m in messages if "software rasterizer" in m]
        assert vulkan_probe.DV5_NO_VULKAN_EFFECT_CUDA in warning
        # Only Profile 5 thumbnails made on the CPU get the tint, so the general effect isn't claimed.
        assert vulkan_probe.DV5_NO_VULKAN_EFFECT not in warning
        assert "Profile 5 thumbnails made on the CPU get a green and purple tint." in warning
        assert vulkan_probe.NVIDIA_WSL2_CREDITS_FIX in warning
