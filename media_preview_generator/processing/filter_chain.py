"""FFmpeg ``-vf`` filter-chain builders: the HDR10 zscale tone-map and the Dolby Vision Profile 5 paths.

The SDR and HDR10 / DV Profile 7+8 chains are put together per run by ``ffmpeg_runner``'s ``_assemble_vf``,
which knows whether that run scales on the GPU.
"""

from __future__ import annotations

from collections.abc import Sequence

# Recognised DV5 filter-chain kinds.  Each maps to a specific hardware-path
# produced by :func:`build_dv5_vf`.  Kept as plain strings (not an Enum) so
# callers can compare ``path_kind`` with them directly.
DV5_PATH_INTEL_OPENCL = "opencl_dv5_intel"
DV5_PATH_VAAPI_VULKAN = "libplacebo_vaapi"
DV5_PATH_LIBPLACEBO = "libplacebo_dv5"
DV5_PATH_NVIDIA_CUDA = "cuda_dv5_nvidia"
DV5_PATH_APPLE_VIDEOTOOLBOX = "videotoolbox_dv5_apple"

# For SDR chains, ahead of the scaler. Some videos switch part-way to a "reserved" transfer tag, which FFmpeg's scaler
# refuses to convert, so the run stops there with half its frames. It only relabels frames (GPU surfaces too) and leaves
# their pixels alone. HDR chains read the real tag and never get it.
SDR_TRANSFER_FILTER = "setparams=color_trc=bt709"

# Output options for a run that writes one picture per interval with ``build_fps_filter``, where a picture's place in
# the sequence is its time. When a video's size changes part-way, or any setting that makes a GPU decoder start again,
# FFmpeg rebuilds the filter chain and the new fps filter counts from 0 s again. By default FFmpeg keeps pictures up to
# two places late, so repeats got in and every later picture was up to two intervals late. Pictures come exactly one
# place apart, so anything half a place late is a repeat.
DROP_REPEATED_PICTURES = ("-frame_drop_threshold", "0.5")

# jellyfin-ffmpeg's tonemap_opencl / tonemap_cuda options for Dolby Vision Profile 5. No ``peak``, so each frame's peak
# comes from its RPU (L1 max), as libplacebo does: an override (``peak=100`` and anything lower all mean 1000 nits)
# made thumbnails about half as bright as libplacebo's. ``tradeoff=0`` because the filters' low-power mode (auto-on
# for small Intel iGPUs and low-end NVIDIA cards) skips the per-frame peak and stays at 1000 nits; it saves per-pixel
# work, which doesn't matter when only one frame every few seconds reaches the filter.
_DV5_PEAK_OPTS = "desat=0:tradeoff=0"


# Leaves out a frame that comes after a later one. Where packets were dropped, a decoder can hand on the next keyframe
# before the last frames it held, and ``fps`` would then show one of those for the keyframe.
FRAMES_IN_ORDER_FILTER = "select='isnan(prev_selected_pts)+gt(pts,prev_selected_pts)'"


def build_fps_filter(fps_value: float) -> str:
    """Return the ``fps`` filter that picks one thumbnail per interval, thumbnail *i* at ``i / fps_value`` seconds.

    ``start_time=0`` pins the first thumbnail to 0 s. Without it ``round=up`` starts at the first interval mark at or
    after the video's first frame, so for a video that starts even 1 ms after the audio (41 of 400 sampled library MKVs,
    by up to 83 ms) FFmpeg filled thumbnail 0 with a copy of thumbnail 1, and a clip shorter than the interval got no
    thumbnail at all (issue #408).

    Args:
        fps_value: Thumbnails per second (``1 / interval``).

    Returns:
        The filter, for the front of a ``-vf`` chain.
    """
    return f"fps=fps={fps_value}:round=up:start_time=0"


def build_hdr10_zscale_chain(tonemap_algorithm: str, input_options: Sequence[str] = ()) -> str:
    """Return the software tone-map chain that turns HDR10 (or a DV base layer) into SDR yuv420p.

    Args:
        tonemap_algorithm: FFmpeg ``tonemap`` algorithm (e.g. ``hable``).
        input_options: Extra ``zscale`` input-colour options (``tin=``, ``pin=``, ``min=``) for streams whose
            tags are missing; they precede the linearisation step.

    Returns:
        The filter chain, without fps or scale filters.
    """
    zscale_input = ":".join([*input_options, "t=linear", "npl=100"])
    return (
        f"zscale={zscale_input},format=gbrpf32le,"
        f"zscale=p=bt709,tonemap={tonemap_algorithm}:desat=0,"
        "zscale=t=bt709:m=bt709:r=tv,format=yuv420p"
    )


def build_dv5_vf(
    path_kind: str,
    tonemap_algorithm: str,
    fps_value: float,
    base_scale: str,
) -> str:
    """Return the ``-vf`` filter string for a DV Profile 5 thumbnail run.

    Five vendor variants share the same high-level shape:

        fps-drop → upload-to-GPU → tonemap → hwdownload → format → scale

    but differ in the GPU hop and tonemap filter:

    * ``opencl_dv5_intel``   – VAAPI → OpenCL hwmap, ``tonemap_opencl``
      (Jellyfin's DV-aware patch).  The only path that handles DV5 RPU on
      an Intel iGPU without spilling to libplacebo on a different device.
    * ``libplacebo_vaapi``   – VAAPI → Vulkan hwmap (DMA-BUF), libplacebo.
      Used for AMD Radeon. Intel takes OpenCL instead: Mesa ANV's Vulkan
      interop is broken on DV5.
    * ``cuda_dv5_nvidia``    – NVDEC frames stay CUDA surfaces,
      ``tonemap_cuda`` with ``apply_dovi`` (Jellyfin's patch) reads the RPU
      on the GPU.  No GPU hop and no Vulkan device, so it also works where
      the only Vulkan driver can't take CUDA frames (Mesa Dozen under WSL2).
      Used for NVIDIA when the FFmpeg build has the filter.
    * ``videotoolbox_dv5_apple`` – VideoToolbox frames stay on the GPU,
      ``tonemap_videotoolbox`` (jellyfin-ffmpeg) reads the RPU.  The
      only Apple path: the jellyfin-ffmpeg the macOS installer brings has
      no libplacebo.
    * ``libplacebo_dv5``     – CPU → Vulkan hwupload, libplacebo.  Used
      for NVIDIA without ``tonemap_cuda`` (CUDA→Vulkan interop is not
      available in FFmpeg), for the NVIDIA retry after ``tonemap_cuda``
      fails, and for the software-decode + libplacebo retry fallback.

    The paths whose frames stay on the GPU until ``hwdownload`` (all but
    ``libplacebo_dv5``) need the caller to put the stream's turn filters
    at the front of ``base_scale``: FFmpeg only turns frames in memory.

    ``fps`` is placed first across all variants, which is:
      * required on NVIDIA Turing (fps-inside-libplacebo exhausts the
        Vulkan image allocator with VK_ERROR_OUT_OF_DEVICE_MEMORY at
        4K p010);
      * significantly faster on Intel OpenCL (17× vs 2.7× measured); and
      * RPU-safe because fps only drops frames on timestamps — it never
        touches pixel data or side-data.

    ``contrast=1.3, saturation=1.3`` on the libplacebo paths restore the
    punch that the default PQ→SDR curve leaves on the table (checked by eye
    on dark, mid and bright scenes).

    Raises:
        ValueError: if ``path_kind`` is not a recognised DV5 variant.
    """
    fps = build_fps_filter(fps_value)
    if path_kind == DV5_PATH_INTEL_OPENCL:
        return (
            f"{fps},"
            "setparams=color_primaries=bt2020:"
            "color_trc=smpte2084:colorspace=bt2020nc,"
            "hwmap=derive_device=opencl:mode=read,"
            f"tonemap_opencl=format=nv12:p=bt709:t=bt709:"
            f"m=bt709:tonemap={tonemap_algorithm}"
            f":{_DV5_PEAK_OPTS},"
            f"hwdownload,format=nv12,format=yuv420p,{base_scale}"
        )
    if path_kind == DV5_PATH_NVIDIA_CUDA:
        return (
            f"{fps},"
            f"tonemap_cuda=format=nv12:p=bt709:t=bt709:m=bt709:tonemap={tonemap_algorithm}"
            f":{_DV5_PEAK_OPTS}:apply_dovi=1,"
            f"hwdownload,format=nv12,format=yuv420p,{base_scale}"
        )
    if path_kind == DV5_PATH_APPLE_VIDEOTOOLBOX:
        # Run on an M2 Max on a 4K Profile 5 sample, this chain exited 0 with each of the six tone-mapping algorithms,
        # with correct colours for hable.
        return (
            f"{fps},"
            f"tonemap_videotoolbox=format=nv12:p=bt709:t=bt709:m=bt709:tonemap={tonemap_algorithm}:apply_dovi=1,"
            f"hwdownload,format=nv12,format=yuv420p,{base_scale}"
        )
    libplacebo_opts = f"libplacebo=tonemapping={tonemap_algorithm}:format=yuv420p:contrast=1.3:saturation=1.3"
    if path_kind == DV5_PATH_VAAPI_VULKAN:
        return f"{fps},hwmap=derive_device=vulkan,{libplacebo_opts},hwdownload,format=yuv420p,{base_scale}"
    if path_kind == DV5_PATH_LIBPLACEBO:
        return f"{fps},hwupload,{libplacebo_opts},hwdownload,format=yuv420p,{base_scale}"
    raise ValueError(f"Unknown DV5 path_kind: {path_kind!r}")
