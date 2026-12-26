"""Without hardware Vulkan, Dolby Vision Profile 5 thumbnails have the wrong colours.

The DV5 path no longer runs libplacebo on a software rasteriser (which
painted a green overlay); it extracts frames with no tone mapping. A real
Profile 5 clip run that way in the shipped image came out at normal
brightness with a green and purple tint, not dim as this copy used to say.
Every user-facing surface that describes the no-Vulkan state must say the
colours are wrong, and must not call the thumbnails dim or blame a green
overlay.  Each surface is its own cell — they are independent copies that
drifted together.  The behaviour itself is pinned in
``test_dv_retries.py``
(``test_generate_images_dv_profile5_software_vulkan_uses_dv_safe_filter``).
"""

from __future__ import annotations

import logging
import re
import sys
from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.gpu.cache import _gpu_cache
from media_preview_generator.gpu.vulkan_probe import _reset_vulkan_device_cache
from tests.helpers.vulkan_diag import nvidia_diagnosis

SOFTWARE_DEVICE = "llvmpipe (LLVM 18.1.3, 256 bits) (software) (0x0)"
DIM = re.compile(r"\bdim(?:mer|ly|ness)?\b", re.IGNORECASE)


SHARED_FLASK_APP = True


def _assert_describes_wrong_colours(text: str) -> None:
    lowered = text.lower()
    assert not DIM.search(text), f"still says the thumbnails come out dim: {text!r}"
    assert "green overlay" not in lowered, f"still describes a green overlay: {text!r}"
    assert "wrong colours" in lowered or "wrong colors" in lowered or "green and purple" in lowered, (
        f"doesn't say the colours are wrong: {text!r}"
    )


def _logged(caplog: pytest.LogCaptureFixture, level: int) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.levelno >= level]


@pytest.fixture(autouse=True)
def _no_nvidia_driver_mounted(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hold dv5_no_vulkan_fix to a container with no NVIDIA driver mounted, whatever the test machine has."""
    from media_preview_generator.gpu import vulkan_probe

    monkeypatch.setattr(vulkan_probe, "_NVIDIA_SMI", "nvidia-smi-not-mounted-in-this-test")


@pytest.fixture(autouse=True)
def _fresh_vulkan_cache():
    from media_preview_generator.gpu import vulkan_diagnosis

    vulkan_diagnosis._loader_rejected_logged = False
    _reset_vulkan_device_cache()
    _gpu_cache["result"] = []
    yield
    _reset_vulkan_device_cache()
    _gpu_cache["result"] = None


def test_no_vulkan_probe_or_container_advice_on_macos(monkeypatch: pytest.MonkeyPatch, loguru_caplog) -> None:
    """A macOS node has no Vulkan to find (its FFmpeg has no libplacebo), so the probe and its advice are skipped."""
    from media_preview_generator.gpu import vulkan_probe

    monkeypatch.setattr("media_preview_generator.utils.is_macos", lambda: True)
    with patch.object(vulkan_probe, "_probe_vulkan_device") as probe:
        result = vulkan_probe.get_vulkan_device_info()
        vulkan_probe.get_vulkan_device_info()

    probe.assert_not_called()
    assert result == vulkan_probe.VulkanProbeResult(device=None, is_software=False)
    assert _logged(loguru_caplog, logging.INFO) == []


def _container_gpus(monkeypatch: pytest.MonkeyPatch, tmp_path, *, render_node: bool, nvidia: bool) -> None:
    """Give dv5_no_vulkan_fix a container with (or without) a render node and NVIDIA's control node."""
    from media_preview_generator.gpu import vulkan_probe

    dri = tmp_path / "dri"
    dri.mkdir(exist_ok=True)
    if render_node:
        (dri / "renderD128").touch()
    nvidiactl = tmp_path / "nvidiactl"
    if nvidia:
        nvidiactl.touch()
    monkeypatch.setattr(vulkan_probe, "_RENDER_NODES_GLOB", str(dri / "renderD*"))
    monkeypatch.setattr(vulkan_probe, "NVIDIA_CONTROL_NODE", str(nvidiactl))


@pytest.fixture
def no_gpu_in_the_container(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    _container_gpus(monkeypatch, tmp_path, render_node=False, nvidia=False)


class TestTheFixNamesOnlyTheGpusTheContainerHas:
    @pytest.mark.parametrize(
        ("render_node", "nvidia", "says_nvidia", "says_dev_dri"),
        [
            pytest.param(False, False, True, True, id="no-gpu-at-all"),
            pytest.param(True, True, True, False, id="nvidia"),
            # Issue #408: an Intel GPU that is there and still has no Vulkan (a host kernel too old) gets no step;
            # the per-GPU check says why.
            pytest.param(True, False, False, False, id="intel-or-amd-only"),
            pytest.param(False, True, True, True, id="nvidia-without-a-render-node"),
        ],
    )
    def test_each_step_is_given_only_for_a_gpu_that_needs_it(
        self, render_node, nvidia, says_nvidia, says_dev_dri, monkeypatch: pytest.MonkeyPatch, tmp_path
    ) -> None:
        from media_preview_generator.gpu.vulkan_probe import dv5_no_vulkan_fix

        monkeypatch.delenv("NVIDIA_DRIVER_CAPABILITIES", raising=False)
        _container_gpus(monkeypatch, tmp_path, render_node=render_node, nvidia=nvidia)

        fix = dv5_no_vulkan_fix()

        assert ("NVIDIA_DRIVER_CAPABILITIES=all" in fix) is says_nvidia, fix
        assert ("pass /dev/dri into the container" in fix) is says_dev_dri, fix
        assert fix == "" or (fix.startswith("To fix: ") and fix.endswith(".")), fix

    @pytest.mark.parametrize("device", [None, SOFTWARE_DEVICE], ids=["no-vulkan", "software"])
    def test_an_intel_gpu_without_vulkan_is_sent_to_the_per_gpu_check_not_told_to_pass_dev_dri(
        self, device, monkeypatch: pytest.MonkeyPatch, tmp_path, loguru_caplog
    ) -> None:
        monkeypatch.delenv("NVIDIA_DRIVER_CAPABILITIES", raising=False)
        _container_gpus(monkeypatch, tmp_path, render_node=True, nvidia=False)

        hit = _first_probe_line(loguru_caplog, device, logging.INFO if device is None else logging.WARNING)

        _assert_describes_wrong_colours(hit)
        assert "/dev/dri" not in hit and "NVIDIA" not in hit, hit
        assert "  " not in hit, hit
        if device is not None:
            assert "GPU device tuning says why each GPU can't use Vulkan" in hit, hit


@pytest.mark.usefixtures("no_gpu_in_the_container")
class TestProbeLogs:
    @pytest.mark.parametrize("error", [FileNotFoundError("ffmpeg"), PermissionError("denied")])
    def test_launch_failure_warns_once_and_says_wrong_colours(self, error: Exception, loguru_caplog) -> None:
        from media_preview_generator.gpu.vulkan_probe import get_vulkan_device_info

        with (
            patch("media_preview_generator.gpu.vulkan_probe.is_hwaccel_available", return_value=True),
            patch("media_preview_generator.subprocesses.bounded_process.run_bounded", side_effect=error),
        ):
            get_vulkan_device_info()

        messages = _logged(loguru_caplog, logging.WARNING)
        assert len(messages) == 1, messages
        assert str(error) in messages[0]
        _assert_describes_wrong_colours(messages[0])

    def test_debug_line_says_wrong_colours_when_ffmpeg_lacks_vulkan(self, loguru_caplog) -> None:
        from media_preview_generator.gpu.vulkan_probe import _probe_vulkan_device

        with patch("media_preview_generator.gpu.vulkan_probe.is_hwaccel_available", return_value=False):
            _probe_vulkan_device()

        messages = _logged(loguru_caplog, logging.DEBUG)
        hits = [m for m in messages if "without Vulkan" in m]
        assert len(hits) == 1, messages
        _assert_describes_wrong_colours(hits[0])

    def test_all_strategies_failed_warning_names_the_fix(self, monkeypatch: pytest.MonkeyPatch, loguru_caplog) -> None:
        monkeypatch.delenv("NVIDIA_DRIVER_CAPABILITIES", raising=False)
        hit = _all_strategies_failed_line(loguru_caplog)

        _assert_describes_wrong_colours(hit)
        assert "NVIDIA_DRIVER_CAPABILITIES=all" in hit

    def test_on_a_node_the_help_names_the_console_output_of_docker_and_a_mac(
        self, monkeypatch: pytest.MonkeyPatch, loguru_caplog
    ) -> None:
        monkeypatch.setenv("MODE", "node")
        hit = _first_probe_line(loguru_caplog, SOFTWARE_DEVICE, logging.WARNING)

        assert "console output taken at LOG_LEVEL=DEBUG (docker logs, or the node's log files on a Mac)" in hit

    @pytest.mark.parametrize(
        ("device", "level"),
        [
            pytest.param(None, logging.INFO, id="no-vulkan"),
            pytest.param(SOFTWARE_DEVICE, logging.WARNING, id="software"),
        ],
    )
    def test_first_probe_outcome_says_wrong_colours_and_names_the_fix(
        self, device: str | None, level: int, monkeypatch: pytest.MonkeyPatch, loguru_caplog
    ) -> None:
        monkeypatch.delenv("NVIDIA_DRIVER_CAPABILITIES", raising=False)
        hit = _first_probe_line(loguru_caplog, device, level)

        _assert_describes_wrong_colours(hit)
        assert "NVIDIA_DRIVER_CAPABILITIES=all" in hit
        assert "hardware Vulkan driver" in hit

    @pytest.mark.parametrize(
        ("caps", "already_asked"),
        [
            pytest.param(None, False, id="caps-unset"),
            pytest.param("compute,video,utility", False, id="caps-without-graphics"),
            pytest.param("all", True, id="caps-all"),
            pytest.param("compute,video,utility,graphics", True, id="caps-with-graphics"),
        ],
    )
    @pytest.mark.parametrize("surface", ["all-strategies-failed", "no-vulkan", "software"])
    def test_the_fix_doesnt_ask_for_a_capability_the_container_already_has(
        self, surface: str, caps: str | None, already_asked: bool, monkeypatch: pytest.MonkeyPatch, loguru_caplog
    ) -> None:
        if caps is None:
            monkeypatch.delenv("NVIDIA_DRIVER_CAPABILITIES", raising=False)
        else:
            monkeypatch.setenv("NVIDIA_DRIVER_CAPABILITIES", caps)

        if surface == "all-strategies-failed":
            hit = _all_strategies_failed_line(loguru_caplog)
        elif surface == "no-vulkan":
            hit = _first_probe_line(loguru_caplog, None, logging.INFO)
        else:
            hit = _first_probe_line(loguru_caplog, SOFTWARE_DEVICE, logging.WARNING)

        assert ("set NVIDIA_DRIVER_CAPABILITIES=all" in hit) is not already_asked, hit
        assert (RUNTIME_FIX in hit) is already_asked, hit
        assert "on Intel/AMD, pass /dev/dri into the container" in hit


class TestTheNvidiaStepWhenTheDriverIsMounted:
    """Issue #419: with the NVIDIA runtime already in use, "add --runtime=nvidia" sends users in circles; a host that
    has the graphics files but doesn't pass them on needs the host check and the mount steps instead."""

    @pytest.mark.parametrize(
        ("diag", "says_host_driver"),
        [
            pytest.param("graphics-files-all-missing", True, id="no-graphics-files"),
            pytest.param("icd-present", False, id="icd-present"),
            pytest.param("only-icd-missing", False, id="only-icd-missing"),
        ],
    )
    def test_the_nvidia_step_names_the_host_driver_only_when_no_graphics_file_arrived(
        self, diag: str, says_host_driver: bool, monkeypatch: pytest.MonkeyPatch, tmp_path
    ) -> None:
        from media_preview_generator.gpu import vulkan_check, vulkan_probe

        monkeypatch.setenv("NVIDIA_DRIVER_CAPABILITIES", "all")
        _container_gpus(monkeypatch, tmp_path, render_node=False, nvidia=True)
        # Any program on PATH stands for nvidia-smi: one written to the temp folder can't run where that is noexec.
        monkeypatch.setattr(vulkan_probe, "_NVIDIA_SMI", sys.executable)
        facts = {
            "graphics-files-all-missing": nvidia_diagnosis(**NO_GRAPHICS_FILES),
            "icd-present": nvidia_diagnosis(),
            "only-icd-missing": nvidia_diagnosis(nvidia_icd_json_path=None),
        }[diag]
        monkeypatch.setattr(vulkan_check, "diagnose_nvidia_environment", lambda: facts)

        fix = vulkan_probe.dv5_no_vulkan_fix()

        assert RUNTIME_FIX not in fix, fix
        assert "--runtime=nvidia" not in fix, fix
        assert ("find / -xdev -name 'libGLX_nvidia.so*'" in fix) is says_host_driver, fix
        assert ("#nvidia-graphics-files-missing-from-the-container" in fix) is says_host_driver, fix
        assert ("install the host's full NVIDIA driver" in fix) is says_host_driver, fix
        assert "on Intel/AMD, pass /dev/dri into the container" in fix, fix


class TestTheFixUnderWsl2:
    """Issue #460: under WSL2 the reporter set NVIDIA_DRIVER_CAPABILITIES=all and was sent to find libGLX_nvidia and
    install a Linux driver, neither of which exists there; the one fix is Mesa's Dozen driver."""

    @pytest.mark.parametrize("caps", ["all", None], ids=["graphics-asked-for", "no-capabilities"])
    @pytest.mark.parametrize("render_node", [False, True], ids=["no-dev-dri", "dev-dri"])
    def test_the_only_step_is_the_dozen_guide(
        self, caps: str | None, render_node: bool, monkeypatch: pytest.MonkeyPatch, tmp_path
    ) -> None:
        from media_preview_generator.gpu import vulkan_check, vulkan_probe

        if caps:
            monkeypatch.setenv("NVIDIA_DRIVER_CAPABILITIES", caps)
        else:
            monkeypatch.delenv("NVIDIA_DRIVER_CAPABILITIES", raising=False)
        _container_gpus(monkeypatch, tmp_path, render_node=render_node, nvidia=False)
        # Any program on PATH stands for nvidia-smi: one written to the temp folder can't run where that is noexec.
        monkeypatch.setattr(vulkan_probe, "_NVIDIA_SMI", sys.executable)
        monkeypatch.setattr(vulkan_probe, "is_wsl2", lambda: True)
        monkeypatch.setattr(vulkan_check, "diagnose_nvidia_environment", lambda: nvidia_diagnosis(**NO_GRAPHICS_FILES))

        fix = vulkan_probe.dv5_no_vulkan_fix()

        assert fix == (
            "To fix: on Windows (WSL2), NVIDIA has no Vulkan driver for Linux containers: add Mesa's Dozen driver to "
            "the image as https://mediapreviewgenerator.dev/hdr-dolby-vision-thumbnails/#nvidia-on-windows-wsl2 shows."
        ), fix

    def test_the_dashboard_card_points_at_the_dozen_guide_not_the_linux_driver(self) -> None:
        from media_preview_generator.gpu.vulkan_diagnosis import nvidia_body_html

        body = nvidia_body_html("nvidia_wsl2", nvidia_diagnosis(**NO_GRAPHICS_FILES), "RTX 3070")

        assert "Dozen" in body, body
        assert "<code>/usr/lib/wsl</code>" in body, body
        assert 'href="https://mediapreviewgenerator.dev/hdr-dolby-vision-thumbnails/#nvidia-on-windows-wsl2"' in body
        assert "libGLX_nvidia" not in body, body
        assert "full driver" not in body, body

    def test_the_diagnosis_reports_wsl2(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from media_preview_generator.gpu import vulkan_check

        monkeypatch.setattr(vulkan_check, "is_wsl2", lambda: True)

        assert vulkan_check.diagnose_nvidia_environment()["wsl2"] is True


RUNTIME_FIX = (
    "on NVIDIA, the NVIDIA driver isn't in the container: start it with the NVIDIA runtime (Docker Compose: "
    "runtime: nvidia; docker run: --runtime=nvidia or --gpus all)"
)


def _all_strategies_failed_line(caplog: pytest.LogCaptureFixture) -> str:
    from media_preview_generator.gpu.vulkan_probe import get_vulkan_device_info

    no_device = MagicMock(returncode=0, stderr="[Vulkan Loader] No ICDs found\n")
    with (
        patch("media_preview_generator.gpu.vulkan_probe.is_hwaccel_available", return_value=True),
        patch("media_preview_generator.subprocesses.bounded_process.run_bounded", return_value=no_device),
        patch("media_preview_generator.gpu.vulkan_probe.find_nvidia_icd_json", return_value=None),
        patch("media_preview_generator.gpu.vulkan_probe.find_nvidia_egl_vendor_json", return_value=None),
        patch("media_preview_generator.gpu.vulkan_probe.find_libegl_nvidia", return_value=None),
    ):
        get_vulkan_device_info()

    messages = _logged(caplog, logging.WARNING)
    hits = [m for m in messages if "couldn't be detected" in m]
    assert len(hits) == 1, messages
    return hits[0]


def _first_probe_line(caplog: pytest.LogCaptureFixture, device: str | None, level: int) -> str:
    from media_preview_generator.gpu.vulkan_probe import get_vulkan_device_info

    with patch("media_preview_generator.gpu.vulkan_probe._probe_vulkan_device", return_value=device):
        get_vulkan_device_info()

    messages = _logged(caplog, level)
    hits = [m for m in messages if "Dolby Vision" in m]
    assert len(hits) == 1, messages
    return hits[0]


NO_GRAPHICS_FILES = {
    "nvidia_icd_json_path": None,
    "libnvidia_glvkspirv_found": False,
    "libegl_nvidia_found": False,
}
NVIDIA = {"type": "NVIDIA", "device": "/dev/nvidia0", "name": "NVIDIA GeForce RTX 3080"}


class TestDashboardWarning:
    def test_the_warning_header_says_wrong_colours_when_vulkan_is_software(self) -> None:
        from media_preview_generator.gpu.vulkan_diagnosis import get_vulkan_info

        _gpu_cache["result"] = []
        with (
            patch("media_preview_generator.gpu.vulkan_probe._probe_vulkan_device", return_value=SOFTWARE_DEVICE),
            patch("media_preview_generator.web.routes.api_vulkan.glob.glob", return_value=[]),
        ):
            warning = get_vulkan_info()["warning"]

        _assert_describes_wrong_colours(warning)

    @pytest.mark.parametrize(
        ("driver_version", "blames_regression"),
        [
            pytest.param("575.51.02", True, id="in-570-579"),
            pytest.param("595.99.02", False, id="issue-419-newer-driver"),
            pytest.param("550.54.15", False, id="older-driver"),
            pytest.param(None, True, id="unknown-version"),
        ],
    )
    def test_the_icd_missing_case_blames_the_570_regression_only_for_those_drivers(
        self, driver_version: str | None, blames_regression: bool
    ) -> None:
        from media_preview_generator.gpu.vulkan_diagnosis import nvidia_body_html

        facts = nvidia_diagnosis(nvidia_icd_json_path=None, nvidia_driver_version=driver_version)
        body = nvidia_body_html("nvidia_icd_missing", facts, "RTX")

        assert ("Most likely cause: a known regression" in body) is blames_regression, body
        assert ("upgrade your host NVIDIA driver" in body) is blames_regression, body
        assert "nvidia-container-toolkit#1559" in body, body
        if driver_version:
            assert driver_version in body, body

    def test_the_no_graphics_files_case_has_the_host_check_and_both_outcomes(self) -> None:
        """Issue #419: the reporter's host had the files and still sent none, so "the host driver has no Vulkan" was
        wrong; and --gpus all does bring the files, so blaming it was wrong too."""
        from media_preview_generator.gpu.vulkan_diagnosis import nvidia_body_html

        body = nvidia_body_html(
            "nvidia_graphics_libs_missing",
            nvidia_diagnosis(**NO_GRAPHICS_FILES, nvidia_driver_version="595.99.02"),
            "NVIDIA GeForce RTX 3050",
        )

        assert "570" not in body, body
        assert "--gpus all" not in body, body
        assert "find / -xdev -name 'libGLX_nvidia.so*' 2&gt;/dev/null" in body, body
        assert "isn't passing them in" in body, body
        assert (
            'href="https://mediapreviewgenerator.dev/hdr-dolby-vision-thumbnails/'
            '#nvidia-graphics-files-missing-from-the-container"' in body
        ), body
        assert "installed without its graphics part" in body, body

    @pytest.mark.parametrize("without_driver", [True, False], ids=["device-without-driver", "no-nvidia-device"])
    def test_no_gpu_names_the_nvidia_runtime_when_an_nvidia_device_came_without_its_driver(
        self, without_driver: bool
    ) -> None:
        from media_preview_generator.gpu.vulkan_diagnosis import get_vulkan_info

        _gpu_cache["result"] = []
        with (
            patch("media_preview_generator.gpu.vulkan_probe._probe_vulkan_device", return_value=SOFTWARE_DEVICE),
            patch("media_preview_generator.web.routes.api_vulkan.glob.glob", return_value=[]),
            patch(
                "media_preview_generator.gpu.vulkan_diagnosis.nvidia_gpu_without_driver", return_value=without_driver
            ),
        ):
            warning = get_vulkan_info()["warning"]

        assert ("no nvidia-smi" in warning) is without_driver, warning
        assert ("runtime: nvidia" in warning) is without_driver, warning
        assert ("No GPU detected in this container" in warning) is not without_driver, warning

    def test_loader_rejected_log_says_wrong_colours_when_nvidia_checks_pass(self, loguru_caplog) -> None:
        from media_preview_generator.gpu.vulkan_diagnosis import get_vulkan_info

        _gpu_cache["result"] = [NVIDIA]
        with (
            patch("media_preview_generator.gpu.vulkan_probe._probe_vulkan_device", return_value=SOFTWARE_DEVICE),
            patch("media_preview_generator.web.routes.api_vulkan.glob.glob", return_value=[]),
            patch(
                "media_preview_generator.gpu.vulkan_diagnosis.diagnose_vulkan_environment",
                return_value=nvidia_diagnosis(),
            ),
        ):
            get_vulkan_info()
            get_vulkan_info()  # routine poll: must not log again

        messages = _logged(loguru_caplog, logging.WARNING)
        hits = [m for m in messages if "loader still rejected" in m]
        assert len(hits) == 1, messages
        _assert_describes_wrong_colours(hits[0])

    def test_notification_title_says_wrong_colours_when_vulkan_is_software(self) -> None:
        from media_preview_generator.web.notifications import _build_vulkan_software_fallback_notification

        with (
            patch("media_preview_generator.gpu.vulkan_probe._probe_vulkan_device", return_value=SOFTWARE_DEVICE),
            patch("media_preview_generator.web.routes.api_vulkan.glob.glob", return_value=[]),
        ):
            notification = _build_vulkan_software_fallback_notification()

        assert notification is not None
        _assert_describes_wrong_colours(notification["title"])

    def test_debug_bundle_intro_says_wrong_colours(self, client, auth_headers) -> None:
        with (
            patch("media_preview_generator.gpu.vulkan_probe._probe_vulkan_device", return_value=SOFTWARE_DEVICE),
            patch(
                "media_preview_generator.gpu.vulkan_diagnosis.diagnose_vulkan_environment",
                return_value=nvidia_diagnosis(),
            ),
        ):
            response = client.get("/api/system/vulkan/debug", headers=auth_headers)

        body = response.get_data(as_text=True)
        assert response.status_code == 200
        intro = body.split("--- Probe result ---", 1)[0]
        _assert_describes_wrong_colours(intro)
