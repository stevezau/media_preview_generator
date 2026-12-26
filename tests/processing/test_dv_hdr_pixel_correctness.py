"""Pixel-correctness tests for HDR10 tone-mapping.

What this test catches
----------------------
The unit tests in ``tests/processing/test_filter_chain.py`` assert the filter strings.  These tests run the production
code path (``processing.generator.generate_images``) on a small HDR10 fixture and compare the output JPEG to a
checked-in golden frame by PSNR, so they catch a chain that FFmpeg rejects, a broken scale step, a collapsed
histogram and drift in the tone-mapped picture.

The fixture is HDR10, which takes the zscale chain.  Nothing here reaches libplacebo or the Dolby Vision Profile 5
paths: synthetic DV5 content with a real RPU needs ``dovi_tool`` and a DV-aware encoder (see
``tests/fixtures/media/generate.sh``).

What runs where
---------------
The CPU row needs no GPU and is marked ``integration``.  The vendor rows are marked ``gpu`` and skip only when their
hardware is absent.  On hardware that is there, no output, no frames or a missing golden is a failure.

How to (re)generate the golden frames
-------------------------------------
Each vendor path has its own golden under ``tests/fixtures/golden/`` because hardware tone-mappers quantise
differently than the CPU chain (the NVIDIA scale_cuda + zscale combo lands about 28 dB PSNR from the CPU output,
which is not a bug).  Comparing each vendor against its own prior run keeps the floor tight.  Regenerate only when
asked to, then commit the files with the change::

    MPG_REGENERATE_GOLDENS=1 pytest tests/processing/test_dv_hdr_pixel_correctness.py --no-cov --override-ini="addopts="

If the assertion fails after a deliberate algorithm change (for example swapping ``hable`` for ``mobius``),
regenerate and explain the new behaviour in the commit message.
"""

from __future__ import annotations

import functools
import os
import shutil
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

# Module-level prerequisite checks: skip the whole module when the test
# infrastructure cannot possibly run (no ffmpeg, no Pillow, no numpy).
# This keeps a CI box without ffmpeg from erroring out -- it just
# reports the module as skipped with a clear reason.
FFMPEG = shutil.which("ffmpeg")
if FFMPEG is None:
    pytest.skip("ffmpeg binary not available on PATH", allow_module_level=True)

pytest.importorskip("PIL", reason="Pillow required for pixel comparison")
np = pytest.importorskip("numpy", reason="numpy required for PSNR computation")

from PIL import Image  # noqa: E402

from media_preview_generator.processing.generator import generate_images  # noqa: E402

FIXTURE_DIR = Path(__file__).parents[1] / "fixtures" / "media"
GOLDEN_DIR = Path(__file__).parents[1] / "fixtures" / "golden"

# Pinned thumbnail size matches generate_images()'s base_scale of 320x240
# with force_original_aspect_ratio=decrease.  The 640x360 fixture is 16:9
# so it scales to 320x180.
EXPECTED_W = 320
EXPECTED_H = 180

# Same-vendor PSNR floor.  CPU re-runs against the CPU golden are
# typically infinity (deterministic).  Hardware paths re-run against
# their own per-vendor golden should also be deterministic to within
# JPEG re-encode noise.  45 dB matches the floor cited in commit
# 70cba4e ("pixel-identical -- PSNR > 45 dB across dark, mid, bright")
# and is well above the bug-failure regime (green overlay / black
# frame produce PSNR < 15 dB).
MIN_PSNR_DB = 45.0

# Variance floor.  A frame that tone-maps to all-black or all-white
# (the failure mode of a broken zscale/libplacebo chain) collapses the
# histogram; healthy tone-mapped output of testsrc2 has variance > 1000
# on uint8 luma.  500 is a safety margin.
MIN_LUMA_VARIANCE = 500.0


def _make_config(tmp_folder: str) -> MagicMock:
    """Build a minimal Config mock that exercises generate_images.

    Mirrors the defaults from ``tests/conftest.py:mock_config`` but
    with a 2-second frame interval so the 1-second fixture yields a
    single deterministic frame at t=0.
    """
    c = MagicMock()
    c.thumbnail_interval = 2
    c.thumbnail_quality = 4
    c.tmp_folder = tmp_folder
    c.ffmpeg_path = FFMPEG
    c.ffmpeg_threads = 2
    c.tonemap_algorithm = "hable"
    return c


def _render_first_frame(gpu: str | None, gpu_device_path: str | None, tmp_path: Path) -> Path:
    """Run the production code path against the HDR10 fixture and return the first JPEG produced.

    Raises:
        AssertionError: The run failed or wrote no frame. The caller has already established the hardware is there.
    """
    fixture = FIXTURE_DIR / "hdr10_tiny.mkv"
    assert fixture.exists(), f"HDR10 fixture missing at {fixture} -- run tests/fixtures/media/generate.sh"

    out_dir = tmp_path / "frames"
    out_dir.mkdir()
    config = _make_config(str(tmp_path))

    success, image_count, _hw_used, _seconds, _speed, err_summary = generate_images(
        str(fixture),
        str(out_dir),
        gpu,
        gpu_device_path,
        config,
    )

    assert success and image_count > 0, f"no output for gpu={gpu!r}: {err_summary or 'no error message'}"
    frames = sorted(out_dir.glob("*.jpg"))
    assert frames, f"no JPEGs written for gpu={gpu!r}"
    return frames[0]


def _compute_psnr(a: np.ndarray, b: np.ndarray) -> float:
    """Standard PSNR on uint8 arrays, returns float('inf') for identical
    inputs.  Both arrays must have the same shape and dtype.
    """
    if a.shape != b.shape:
        raise ValueError(f"shape mismatch: {a.shape} vs {b.shape}")
    diff = a.astype(np.float64) - b.astype(np.float64)
    mse = float(np.mean(diff * diff))
    if mse == 0.0:
        return float("inf")
    return 20.0 * float(np.log10(255.0)) - 10.0 * float(np.log10(mse))


def _luma_variance(img: Image.Image) -> float:
    """Variance of the Y channel.  Catches all-black / all-white frames
    (tone-map collapse) without being fooled by a uniform colour cast.
    """
    arr = np.asarray(img.convert("L"), dtype=np.float64)
    return float(arr.var())


# --------------------------------------------------------------------- #
# Vendor probes -- skip individual tests when their hardware is missing #
# --------------------------------------------------------------------- #


def _have_nvidia() -> bool:
    """True if nvidia-smi reports at least one GPU."""
    nvsmi = shutil.which("nvidia-smi")
    if nvsmi is None:
        return False
    try:
        rc = subprocess.run([nvsmi, "-L"], capture_output=True, timeout=5).returncode
    except (subprocess.SubprocessError, OSError):
        return False
    return rc == 0


@functools.cache
def _vaapi_node_for(vendor: str) -> str | None:
    """A render node whose kernel driver is ``vendor``'s and whose VAAPI device FFmpeg can open and decode on.

    Uses the app's own startup check (a real VAAPI decode of the bundled sample), so a node that exists but isn't
    this vendor's (another GPU's renderD128), or one whose VA driver can't open it, skips the row instead of failing
    it with "No VA display found".

    Args:
        vendor: ``"AMD"`` or ``"INTEL"``.

    Returns:
        The render node, or None when this box has no usable one for that vendor.
    """
    from media_preview_generator.gpu.detect import _test_hwaccel_functionality
    from media_preview_generator.gpu.enumeration import get_gpu_devices, get_gpu_vendor_from_driver

    for _card, render_node, driver in get_gpu_devices():
        if get_gpu_vendor_from_driver(driver) == vendor and _test_hwaccel_functionality("vaapi", render_node):
            return render_node
    return None


# Vendor matrix.  Each row carries:
#   * param_id            -- short label used in test reports
#   * gpu                 -- value passed as ``gpu`` to generate_images
#   * gpu_device_path     -- value passed as ``gpu_device_path``, or a
#                            callable finding it (AMD/Intel: the node
#                            that vendor's VAAPI device opens on)
#   * available_predicate -- callable returning False when the vendor's
#                            hardware is missing or can't be opened in
#                            this runner
#   * skip_reason         -- shown to the user when skipping
#   * golden_filename     -- per-vendor checked-in golden under
#                            tests/fixtures/golden/
#
# Per-vendor goldens are deliberate: hardware tone-mappers and JPEG
# encoders quantise differently (NVIDIA scale_cuda + zscale, Intel/AMD
# scale_vaapi + zscale, CPU all-software).  Comparing each vendor
# against its own prior run lets us hold the PSNR floor at 45 dB and
# still catch the green-overlay / black-frame bug shapes -- those would
# drop PSNR below 15 dB regardless of vendor.
VENDOR_MATRIX = [
    pytest.param(
        "nvidia",
        "NVIDIA",
        "cuda",
        _have_nvidia,
        "no nvidia-smi / no NVIDIA GPU detected",
        "hdr10_nvidia_cuda_frame.jpg",
        id="nvidia_cuda",
    ),
    pytest.param(
        "amd",
        "AMD",
        lambda: _vaapi_node_for("AMD"),
        lambda: _vaapi_node_for("AMD") is not None,
        "no AMD render node whose VAAPI device FFmpeg can open",
        "hdr10_amd_vaapi_frame.jpg",
        id="amd_vaapi",
    ),
    pytest.param(
        "intel",
        "INTEL",
        lambda: _vaapi_node_for("INTEL"),
        lambda: _vaapi_node_for("INTEL") is not None,
        "no Intel render node whose VAAPI device FFmpeg can open",
        "hdr10_intel_vaapi_frame.jpg",
        id="intel_vaapi",
    ),
]


# --------------------------------------------------------------------- #
# Tests                                                                  #
# --------------------------------------------------------------------- #


def _check_pixels(label: str, gpu: str | None, device: str | None, golden_filename: str, tmp_path: Path) -> None:
    """Render the fixture on one path and check the frame.

    Three assertions, each tied to a way the chain has broken: the dimensions (a broken scale_cuda / scale_vaapi
    step), the luma variance (an all-black, all-white or single-colour frame), and the PSNR against the path's own
    golden (drift in the tone-mapped picture).
    """
    produced = _render_first_frame(gpu=gpu, gpu_device_path=device, tmp_path=tmp_path)

    assert produced.stat().st_size > 0, f"{label} output JPEG is zero bytes"

    img = Image.open(produced)
    assert img.size == (EXPECTED_W, EXPECTED_H), (
        f"{label} output dims {img.size} != expected ({EXPECTED_W}, {EXPECTED_H}) -- "
        "GPU scale segment or aspect-ratio handling regressed"
    )

    variance = _luma_variance(img)
    assert variance > MIN_LUMA_VARIANCE, (
        f"{label} output luma variance {variance:.1f} below floor {MIN_LUMA_VARIANCE} -- "
        "tone-map collapsed the histogram (the pure-green / black-frame failure mode)"
    )

    golden_path = GOLDEN_DIR / golden_filename
    if os.environ.get("MPG_REGENERATE_GOLDENS"):
        GOLDEN_DIR.mkdir(parents=True, exist_ok=True)
        shutil.copy2(produced, golden_path)
        pytest.skip(f"golden frame written to {golden_path}: commit it")
    assert golden_path.exists(), f"no golden at {golden_path}: run with MPG_REGENERATE_GOLDENS=1 and commit it"

    golden = np.asarray(Image.open(golden_path).convert("RGB"))
    current = np.asarray(img.convert("RGB"))
    psnr = _compute_psnr(golden, current)
    assert psnr >= MIN_PSNR_DB, (
        f"{label} PSNR {psnr:.2f} dB below floor {MIN_PSNR_DB} dB vs {golden_path.name} -- "
        "tone-map output drifted from the committed golden; "
        "if intentional, regenerate the golden and explain in the commit message."
    )


@pytest.mark.integration
def test_cpu_path_pixel_correctness(tmp_path):
    _check_pixels("cpu", None, None, "hdr10_cpu_frame.jpg", tmp_path)


@pytest.mark.gpu
@pytest.mark.parametrize(
    "vendor_id, gpu, device, available, skip_reason, golden_filename",
    VENDOR_MATRIX,
)
def test_vendor_path_pixel_correctness(vendor_id, gpu, device, available, skip_reason, golden_filename, tmp_path):
    if not available():
        pytest.skip(skip_reason)
    if callable(device):
        device = device()

    _check_pixels(vendor_id, gpu, device, golden_filename, tmp_path)


@pytest.mark.tooling
@pytest.mark.parametrize(
    ("devices", "opens", "vendor", "expected"),
    [
        ([("card0", "/dev/dri/renderD128", "nvidia")], {"/dev/dri/renderD128"}, "INTEL", None),
        (
            [("card0", "/dev/dri/renderD128", "nvidia"), ("card1", "/dev/dri/renderD129", "i915")],
            {"/dev/dri/renderD129"},
            "INTEL",
            "/dev/dri/renderD129",
        ),
        ([("card1", "/dev/dri/renderD129", "i915")], set(), "INTEL", None),
        ([("card0", "/dev/dri/renderD128", "amdgpu")], {"/dev/dri/renderD128"}, "AMD", "/dev/dri/renderD128"),
        ([("card0", "/dev/dri/renderD128", "amdgpu")], {"/dev/dri/renderD128"}, "INTEL", None),
    ],
    ids=["nvidia-only", "intel-beside-nvidia", "intel-that-wont-open", "amd", "amd-is-not-intel"],
)
def test_a_vendor_row_runs_on_that_vendors_node_only_when_its_vaapi_device_opens(
    monkeypatch, devices, opens, vendor, expected
):
    """The vendor rows run, on the right node, on a box that has the vendor; elsewhere they skip."""
    import media_preview_generator.gpu.detect as detect
    import media_preview_generator.gpu.enumeration as enumeration

    tried: list[tuple[str, str]] = []

    def fake_test(hwaccel, device_path=None, cuda_device_index=None):
        tried.append((hwaccel, device_path))
        return device_path in opens

    monkeypatch.setattr(enumeration, "get_gpu_devices", lambda: devices)
    monkeypatch.setattr(detect, "_test_hwaccel_functionality", fake_test)
    _vaapi_node_for.cache_clear()
    try:
        assert _vaapi_node_for(vendor) == expected
    finally:
        _vaapi_node_for.cache_clear()
    vendors_nodes = [node for _card, node, driver in devices if enumeration.DRIVER_VENDOR_MAP.get(driver) == vendor]
    assert tried == [("vaapi", node) for node in vendors_nodes], "only that vendor's nodes are opened"
