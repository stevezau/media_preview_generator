"""Why Vulkan isn't usable in this container, worded for the user: what it means, why, and what to do."""

import glob
import html as html_escape

from loguru import logger

from . import vulkan_check
from .cache import ensure_gpu_cache
from .detect import NVIDIA_DRIVER_MISSING_FIX, NVIDIA_DRIVER_MISSING_WHY, nvidia_gpu_without_driver
from .vulkan_check import diagnose_nvidia_environment, nvidia_cause
from .vulkan_probe import NVIDIA_GRAPHICS_FILES_DOCS, NVIDIA_WSL2_DOCS


def _vendor_display_name(gpus: list, vendor: str) -> str:
    """Return a display string for the first GPU matching ``vendor``.

    Falls back to a generic ``"<Vendor> GPU"`` label if no readable name
    is present in the cache, so the warning text stays grammatical even
    when the detection layer only returned the vendor code.
    """
    for g in gpus:
        if g.get("type") != vendor:
            continue
        name = (g.get("name") or "").strip()
        if name and name != vendor:
            return name
        break
    return {
        "NVIDIA": "NVIDIA GPU",
        "INTEL": "Intel GPU",
        "AMD": "AMD GPU",
    }.get(vendor, f"{vendor} GPU")


def diagnose_vulkan_environment() -> dict:
    """The container's NVIDIA Vulkan facts, for the A1-A4 cases and the diagnostic bundle (see
    :func:`.vulkan_check.diagnose_nvidia_environment`)."""
    return diagnose_nvidia_environment()


def gpus_with_vulkan(gpus: list[dict]) -> list[dict]:
    """Copies of the detected GPUs with a ``vulkan`` key: the GPU's Vulkan check as a dict, or None when unknown.

    Computed per response and never stored in the GPU cache, so a re-scan or a changed probe shows at once.
    """
    try:
        checks = vulkan_check.get_vulkan_checks(gpus)
    except Exception as exc:  # the check only adds detail to the GPU list
        logger.warning(
            "Couldn't work out why Vulkan is unavailable ({}: {}). The GPU list is shown without that detail; "
            "GPU detection itself isn't affected.",
            type(exc).__name__,
            exc,
        )
        checks = [None] * len(gpus)
    from .vulkan_check import shown_check

    return [{**gpu, "vulkan": shown_check(gpu, check)} for gpu, check in zip(gpus, checks, strict=True)]


def _in_icd_regression_range(driver_version: str) -> bool:
    """Whether an NVIDIA driver version is one of the 570.x-579.x releases that leave nvidia_icd.json out."""
    major = driver_version.split(".", 1)[0]
    return major.isdigit() and 570 <= int(major) <= 579


def nvidia_body_html(cause: str, diag: dict, nvidia_name: str) -> str:
    """The HTML explaining one NVIDIA Vulkan failure (cases A1, A1b, A2-A4) and how to fix it.

    Args:
        cause: One of the ``nvidia_*`` causes from :func:`.vulkan_check.nvidia_cause`.
        diag: The facts from :func:`diagnose_vulkan_environment`.
        nvidia_name: The GPU's display name (escaped here).

    Returns:
        HTML starting with the GPU's name, with no page header or footer.
    """
    nvidia_name_esc = html_escape.escape(nvidia_name)
    if cause == "nvidia_wsl2":
        body = (
            f"Your GPU: {nvidia_name_esc}"
            "<br><br>"
            "On Windows (Docker Desktop, WSL2), NVIDIA's driver gives Linux containers CUDA but no Vulkan, "
            "whatever <code>NVIDIA_DRIVER_CAPABILITIES</code> says."
            "<br><br>"
            '<span class="small">Fix: add Mesa\'s Dozen Vulkan driver to the image and mount '
            "<code>/usr/lib/wsl</code> into the container; "
            f'<a href="{NVIDIA_WSL2_DOCS}" target="_blank" rel="noopener">this guide</a> has the steps.</span>'
        )
    elif cause == "nvidia_no_graphics_cap":
        # Case A1: NVIDIA_DRIVER_CAPABILITIES is missing 'graphics'.
        # nvidia-container-toolkit didn't inject the Vulkan ICD at all.
        # This is ~80% of real pure-NVIDIA reports.
        current_caps = diag["nvidia_capabilities"] or "(unset)"
        logger.debug(
            "Vulkan warning: selected Case A1 (missing 'graphics' capability) for {!r}; NVIDIA_DRIVER_CAPABILITIES={!r}",
            nvidia_name,
            current_caps,
        )
        body = (
            f"Your GPU: {nvidia_name_esc}"
            "<br><br>"
            "Your NVIDIA card is working for video decoding, but "
            "the container was started <strong>without the "
            "<code>graphics</code> NVIDIA driver capability</strong>. "
            "The NVIDIA Container Toolkit only injects the NVIDIA "
            "Vulkan driver into the container when <code>graphics</code> "
            "(or <code>all</code>) is declared; the "
            "<code>compute,video,utility</code> trio that people "
            "usually start with only covers CUDA, NVDEC/NVENC, and "
            "<code>nvidia-smi</code>."
            "<br><br>"
            f'<div class="small">Your container\'s current value: '
            f"<code>NVIDIA_DRIVER_CAPABILITIES={html_escape.escape(current_caps)}</code>"
            "</div>"
            "<br>"
            '<span class="small">Fix: change '
            "<code>NVIDIA_DRIVER_CAPABILITIES</code> to "
            "<code>all</code> and restart the container:</span>"
            '<ul class="small mb-0 mt-1">'
            "<li>Docker run: add "
            "<code>-e NVIDIA_DRIVER_CAPABILITIES=all</code></li>"
            "<li>Docker Compose: under "
            "<code>environment:</code>, add "
            "<code>- NVIDIA_DRIVER_CAPABILITIES=all</code></li>"
            "<li>Unraid: set "
            "<em>NVIDIA Driver Capabilities</em> to <code>all</code> "
            "in the template</li>"
            "</ul>"
            '<div class="small mt-2">This is the single most common '
            "cause of this warning on NVIDIA-only hosts. After the "
            "restart those previews come out with the right colors.</div>"
        )
    elif cause == "nvidia_graphics_libs_missing":
        # Case A1b (issue #419): graphics is asked for, CUDA works, but not one graphics file arrived — not the
        # ICD JSON, not libEGL_nvidia, not glvkspirv. The host driver has no graphics part, or its container setup
        # doesn't pass it on (a Synology/ARC driver had the files on the host and still sent none).
        logger.debug(
            "Vulkan warning: selected Case A1b (graphics cap set but no NVIDIA graphics files at all) for {!r}",
            nvidia_name,
        )
        body = (
            f"Your GPU: {nvidia_name_esc}"
            "<br><br>"
            "<code>NVIDIA_DRIVER_CAPABILITIES</code> asks for graphics and CUDA works, but none of NVIDIA's "
            "graphics driver files (<code>libGLX_nvidia.so</code>, <code>libEGL_nvidia.so</code>, "
            "<code>libnvidia-glvkspirv.so</code>) reached the container, so there is no NVIDIA Vulkan "
            "driver to use."
            "<br><br>"
            '<span class="small">Fix: look for those files on the host (not in this '
            "container):</span>"
            "<div class=\"small mt-1\"><code>find / -xdev -name 'libGLX_nvidia.so*' 2&gt;/dev/null</code></div>"
            '<ul class="small mb-0 mt-1">'
            "<li>It finds them: the host's NVIDIA container setup isn't passing them in. "
            "Mount them into the container yourself; "
            f'<a href="{NVIDIA_GRAPHICS_FILES_DOCS}" target="_blank" rel="noopener">this guide</a> '
            "has the lines to add.</li>"
            "<li>It finds nothing: the host's NVIDIA driver was installed without its graphics "
            "part. Install the full driver.</li>"
            "</ul>"
        )
    elif cause == "nvidia_icd_missing":
        # Case A2: graphics capability is set and NVIDIA's graphics libraries arrived, but the ICD JSON didn't.
        # Driver 570-579 leave it out (nvidia-container-toolkit#1041); otherwise it's a CDI manifest bug (#1559).
        driver_version = diag["nvidia_driver_version"]
        logger.debug(
            "Vulkan warning: selected Case A2 (graphics cap set but nvidia_icd.json missing) for {!r}; driver_version={!r}",
            nvidia_name,
            driver_version,
        )
        regression = (
            "a known regression on NVIDIA driver versions "
            "570.x to 579.x where the ICD is not "
            "injected into containers "
            '(<a href="https://github.com/NVIDIA/nvidia-container-toolkit/issues/1041" '
            'target="_blank" rel="noopener">'
            "nvidia-container-toolkit#1041</a>). "
            "Fix: upgrade your host NVIDIA driver "
            "to 580 or newer, or downgrade to "
            "550."
        )
        cdi = (
            "your NVIDIA runtime is using the CDI mode and its CDI "
            "manifest is missing Vulkan files "
            '(<a href="https://github.com/NVIDIA/nvidia-container-toolkit/issues/1559" '
            'target="_blank" rel="noopener">'
            "nvidia-container-toolkit#1559</a>). Switch to legacy "
            'mode by setting <code>mode = "legacy"</code> in '
            "<code>/etc/nvidia-container-runtime/config.toml</code> "
            "on the host."
        )
        if driver_version and not _in_icd_regression_range(driver_version):
            causes = (
                f'<span class="small">Likely cause: {cdi}</span>'
                f'<div class="small mt-2">Detected host NVIDIA driver: '
                f"<code>{html_escape.escape(driver_version)}</code> (not one of the 570.x to 579.x versions "
                "that leave the file out).</div>"
            )
        else:
            driver_line = ""
            if driver_version:
                driver_line = (
                    f'<div class="small mt-2">Detected host NVIDIA driver: '
                    f"<code>{html_escape.escape(driver_version)}</code>, one of the versions with this "
                    "regression.</div>"
                )
            causes = (
                f'<span class="small">Most likely cause: {regression}</span>'
                f'<br><br><span class="small">Less likely cause: if {cdi}</span>'
                f"{driver_line}"
            )
        body = (
            f"Your GPU: {nvidia_name_esc}"
            "<br><br>"
            "<code>NVIDIA_DRIVER_CAPABILITIES</code> looks correct, "
            "but the NVIDIA Vulkan ICD file "
            "(<code>nvidia_icd.json</code>) is not present inside "
            "the container. The NVIDIA Container Toolkit should "
            "have injected it and didn't."
            "<br><br>"
            f"{causes}"
        )
    elif cause == "nvidia_spirv_missing":
        # Case A3: ICD JSON exists but the supporting library is
        # missing. Almost always the CDI manifest bug (#1559).
        logger.debug(
            "Vulkan warning: selected Case A3 (nvidia_icd.json at {} but libnvidia-glvkspirv not found) for {!r}",
            diag["nvidia_icd_json_path"],
            nvidia_name,
        )
        body = (
            f"Your GPU: {nvidia_name_esc}"
            "<br><br>"
            "Your NVIDIA Vulkan driver file is present (found at "
            f"<code>{html_escape.escape(diag['nvidia_icd_json_path'])}</code>) "
            "but a required supporting library, "
            "<code>libnvidia-glvkspirv.so</code>, is not. The ICD "
            "loads and then immediately fails to resolve its own "
            "dependencies, so the loader discards it and falls back "
            "to software rendering."
            "<br><br>"
            '<span class="small">Root cause: a '
            "known NVIDIA Container Toolkit bug where the CDI "
            "manifest only lists the ICD JSON, not the library it "
            "depends on "
            '(<a href="https://github.com/NVIDIA/nvidia-container-toolkit/issues/1559" '
            'target="_blank" rel="noopener">'
            "nvidia-container-toolkit#1559</a>).</span>"
            "<br><br>"
            '<span class="small">Fix:</span>'
            '<ul class="small mb-0 mt-1">'
            "<li>Quick fix: switch your NVIDIA "
            "runtime to legacy mode by editing "
            "<code>/etc/nvidia-container-runtime/config.toml</code> "
            'on the host and setting <code>mode = "legacy"</code>, '
            "then restart the container.</li>"
            "<li>Or: regenerate the CDI manifest "
            "with <code>sudo nvidia-ctk cdi generate --output=/etc/cdi/nvidia.yaml</code> "
            "after upgrading to a toolkit version that includes the "
            "fix.</li>"
            "</ul>"
        )
    else:
        # Case A4: everything on the checklist is correct but the
        # loader still rejected the ICD. This is the "please file
        # an issue with diagnostics" path.
        body = (
            f"Your GPU: {nvidia_name_esc}"
            "<br><br>"
            "All the usual NVIDIA container requirements are "
            "satisfied: the <code>graphics</code> capability "
            "is set, the NVIDIA Vulkan ICD file is present at "
            f"<code>{html_escape.escape(diag['nvidia_icd_json_path'] or '(unknown)')}</code>, "
            "and <code>libnvidia-glvkspirv.so</code> is reachable. "
            "Despite all that, the Vulkan loader still rejected the "
            "NVIDIA driver. This is uncommon."
            "<br><br>"
            '<span class="small"><strong>Please file a GitHub '
            "issue</strong> and include the diagnostic bundle from "
            "<code>GET /api/system/vulkan/debug</code> (there's a "
            "<em>Copy diagnostic bundle</em> button just below this "
            "message). The bundle contains the full "
            "<code>VK_LOADER_DEBUG=all</code> trace, which will "
            "usually show exactly why each ICD was rejected.</span>"
        )
    return body


# The loader-rejected diagnosis is polled every minute; log it once per state change.
_loader_rejected_logged = False


def cpu_preview_workers_configured() -> bool:
    """Whether this app has a CPU worker that makes Dolby Vision Profile 5 previews: it tone-maps them on Vulkan
    whatever the GPUs use.

    With the Profile 5 routing rule on (``jobs.routing.profile5_waits_for_gpu``) and a GPU worker making previews now
    (here or on a node, inside its hours), those files wait for the GPU. A GPU that isn't detected or is outside its
    hours leaves them to the CPU, so the warning shows. A GPU worker's own CPU retry after its GPU run fails isn't
    counted: it is rare, and the file's job log says when it tints a Profile 5 file.

    Returns:
        True when there is one, or when the settings can't be read (so the warning stays).
    """
    try:
        from ..job_kinds import JOB_KIND_PREVIEWS
        from ..jobs import shared_pool
        from ..jobs.routing import profile5_waits_for_gpu
        from ..web.settings_manager import get_settings_manager
        from ..worker_groups import configured_cpu_workers_for

        settings = get_settings_manager()
        if configured_cpu_workers_for(settings.worker_groups, JOB_KIND_PREVIEWS) == 0:
            return False
        if not profile5_waits_for_gpu(settings.get("routing_rules")):
            return True
        pool = shared_pool.get_shared_worker_pool()
        return pool is None or not pool.runs_kind_on_other_gpu(JOB_KIND_PREVIEWS, ())
    except Exception as exc:  # a warning that can't read settings must still show
        logger.debug("Vulkan warning: couldn't read the CPU workers ({}); assuming one makes previews.", exc)
        return True


def get_vulkan_info() -> dict:
    """Return Vulkan device info and warn when DV5 thumbnails will have the wrong colours.

    When the cached Vulkan device from ``get_vulkan_device_info()`` is a
    software rasteriser (``llvmpipe`` / ``lavapipe``), builds a
    GPU-aware HTML warning that leads with the user-visible symptom
    (green-and-purple-tinted Dolby Vision Profile 5 thumbnails), then branches on
    what the user can actually do about it:

    - **NVIDIA only** (whether or not ``/dev/dri`` is mapped, as there is no
      Mesa driver to fall back to): the cause ``nvidia_cause`` finds in this
      container.
    - **Intel/AMD (with or without NVIDIA):** host drivers or render-node
      permissions issue (a GPU is only detected with its render node passed in).
    - **NVIDIA passed in without its driver.**
    - **No GPU detected at all:** no hardware visible to the container.

    The shared header avoids jargon like "Vulkan driver misconfigured"
    or "software rasterizer" and explains the mechanism in plain
    English. Per-case bodies name the user's actual GPU.

    None of this is shown when no GPU needs Vulkan for Profile 5
    (``dv5_needs_vulkan``) and no CPU worker makes previews.
    """
    from .vulkan_probe import get_vulkan_device_info

    info = get_vulkan_device_info()
    device = info.device
    is_software = info.is_software

    global _loader_rejected_logged
    result: dict = {"device": device}
    if not is_software:
        _loader_rejected_logged = False
        logger.debug("Vulkan warning: device={!r} is_software=False; no DV5 warning will be shown.", device)
        return result

    try:
        gpus = list(ensure_gpu_cache())
    except Exception as exc:
        logger.warning(
            "Dolby Vision warning: could not list detected GPUs while building the diagnostic message "
            "({}: {}). The warning will still be shown but won't include your GPU model name. "
            "This is cosmetic only: your GPU detection itself isn't affected.",
            type(exc).__name__,
            exc,
        )
        gpus = []

    from .vulkan_probe import dv5_needs_vulkan

    # No GPU needs Vulkan for Profile 5. A CPU worker that makes previews still does, so the warning stays while there
    # is one, worded for the CPU.
    gpus_need_no_vulkan = bool(gpus) and not any(dv5_needs_vulkan(g) for g in gpus)
    if gpus_need_no_vulkan and not cpu_preview_workers_configured():
        # The per-GPU check still says why Vulkan is missing (credits text).
        _loader_rejected_logged = False
        logger.debug("Vulkan warning: device={!r} is software, but no GPU needs it for DV5; no warning.", device)
        return result

    vendors = {g["type"] for g in gpus if g.get("type")}
    has_nvidia = "NVIDIA" in vendors
    has_intel = "INTEL" in vendors
    has_amd = "AMD" in vendors
    has_mesa_vendor = has_intel or has_amd
    dri_render_nodes = glob.glob("/dev/dri/renderD*")

    logger.debug(
        "Vulkan warning inputs: device={!r} vendors={} has_nvidia={} has_mesa={} dri_render_nodes={}",
        device,
        sorted(vendors),
        has_nvidia,
        has_mesa_vendor,
        dri_render_nodes or "[]",
    )

    loader_rejected = False
    nvidia_name = _vendor_display_name(gpus, "NVIDIA") if has_nvidia else ""
    all_names_escaped = ", ".join(
        html_escape.escape(g.get("name") or g.get("type") or "GPU") for g in gpus if g.get("name") or g.get("type")
    )

    header = (
        (
            "Dolby Vision Profile 5 previews made on the CPU come out with a green and purple tint. "
            "The CPU tone maps them (converts the HDR picture to normal colors and brightness) with a "
            "hardware Vulkan driver, and your container does not have one. Your GPU tone maps them without Vulkan."
        )
        if gpus_need_no_vulkan
        else (
            "Dolby Vision Profile 5 previews need the GPU to tone map them "
            "(convert the HDR picture to normal colors and brightness). Your container "
            "does not have a working hardware Vulkan driver for this step, so "
            "those previews are made without tone mapping and come out "
            "with a green and purple tint."
        )
    ) + ("<br><br>All other content (standard video, HDR10, Dolby Vision Profile 7 and 8) is not affected.<br><br>")
    footer = (
        '<div class="small text-muted mt-2">You can dismiss this '
        "warning if you have no Dolby Vision Profile 5 content, or if tinted "
        "previews on those titles don't bother you.</div>"
    )

    # With no Intel or AMD GPU, passing /dev/dri in does nothing, so these
    # users are never sent down that path. Instead, dispatch
    # into one of six sub-cases (WSL2/A1/A1b/A2/A3/A4) based on what
    # diagnose_vulkan_environment() tells us is actually broken, so the
    # warning names the specific fix and the user can act on it.
    if has_nvidia and not has_mesa_vendor:
        diag = diagnose_vulkan_environment()
        cause = nvidia_cause(diag)
        logger.debug("Vulkan warning: selected NVIDIA case {} for {!r}", cause, nvidia_name)
        loader_rejected = cause == "nvidia_loader_rejected"
        if loader_rejected and not _loader_rejected_logged:
            logger.warning(
                "Dolby Vision Profile 5 warning: your NVIDIA driver looks correctly installed in this "
                "container ({!r}, all toolkit checks pass), but the Vulkan loader still rejected it. "
                "This is rare: please open a GitHub issue and include the diagnostic bundle from "
                "Settings → Processing options → GPU device tuning ('Copy diagnostic bundle', or GET "
                "/api/system/vulkan/debug). "
                "Until then, Dolby Vision Profile 5 previews have the wrong colors (no tone mapping); "
                "all other previews are unaffected.",
                nvidia_name,
            )
        body = nvidia_body_html(cause, diag, nvidia_name)
    elif has_mesa_vendor:
        # Detection lists an Intel or AMD GPU only when its render node is in the container, so /dev/dri is passed in
        # already and rendering still fell back to software. Usually host-side.
        logger.debug(
            "Vulkan warning: selected the Intel/AMD case (rendering fell back with /dev/dri passed in) for {}; dri_nodes={}",
            sorted(vendors),
            dri_render_nodes,
        )
        detected = all_names_escaped or "a GPU"
        body = (
            f"Your GPUs: {detected}"
            "<br><br>"
            "The <code>/dev/dri</code> render node is already forwarded "
            "to the container, but the GPU rendering check still "
            "failed. Usually this means one of two things:"
            '<ul class="small mb-0 mt-1">'
            "<li><strong>Your host's GPU drivers are missing or "
            "broken.</strong> Run <code>vainfo</code> on the host "
            "(outside the container). If it does not list your "
            "GPU, install or fix the host's Mesa drivers.</li>"
            "<li><strong>Render node permissions don't match the "
            "container user.</strong> Run "
            "<code>ls -la /dev/dri/renderD*</code> on the host. The "
            "container runs as <code>PUID:PGID</code>, and the render "
            "node's group (usually <code>render</code> or "
            "<code>video</code>) needs to be readable by that user.</li>"
            "</ul>"
        )
    elif nvidia_gpu_without_driver():
        # Case E1 (issue #419): /dev/nvidia* passed in without the NVIDIA runtime, so no GPU was detected.
        logger.debug("Vulkan warning: selected Case E1 (NVIDIA GPU passed in without its driver)")
        body = (
            f"{html_escape.escape(NVIDIA_DRIVER_MISSING_WHY)}"
            "<br><br>"
            '<span class="small">Fix: '
            f"{html_escape.escape(NVIDIA_DRIVER_MISSING_FIX)}</span>"
        )
    else:
        # No GPU detected at all.
        logger.debug("Vulkan warning: selected Case E (no GPU detected)")
        body = (
            "<strong>No GPU detected in this container.</strong>"
            "<br><br>"
            "The container has no GPU visible to it, so GPU rendering "
            "isn't possible at all. Make sure your host has a GPU with "
            "drivers installed, and that the GPU is forwarded to the "
            "container:"
            '<ul class="small mb-0 mt-1">'
            "<li>Intel or AMD: "
            "<code>--device /dev/dri:/dev/dri</code></li>"
            "<li>NVIDIA: "
            "<code>--runtime=nvidia --gpus all</code></li>"
            "</ul>"
        )

    _loader_rejected_logged = loader_rejected
    result["warning"] = header + body + footer
    return result
