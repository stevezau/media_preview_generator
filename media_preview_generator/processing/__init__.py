"""Video processing pipeline: filter-chain assembly, FFmpeg execution,
HDR/DV detection, retry orchestration, BIF packing.

Sub-modules:

* :mod:`.generator`      — :func:`generate_images` drives the per-item
  pipeline (4-tier retry cascade, BIF packing, failure tracking).
  Higher-level dispatch lives in :mod:`.multi_server.process_canonical_path`,
  which fans out to every owning publisher.
* :mod:`.filter_chain`   — builders for the ``-vf`` filter string for
  each vendor / content-format combination. The ``path_kind`` string
  is the single source of truth for which pipeline shape runs.
* :mod:`.ffmpeg_runner`  — subprocess invocation, progress parsing,
  timeout handling.
* :mod:`.hdr_detection`  — pure helpers for detecting DV/HDR content
  and matching FFmpeg stderr signatures on tonemap failure.
* :mod:`.retry_cascade`  — classifier helpers for the 4-tier FFmpeg
  retry cascade (skip-frame → sw libplacebo → DV-safe filter → CPU
  fallback).

The app imports :func:`get_processor_for` from here and everything else
from the sub-module that defines it.
"""

# Importing a vendor module registers its processor, so get_processor_for finds all three.
from . import emby as _emby_processor_module
from . import jellyfin as _jellyfin_processor_module
from . import plex as _plex_processor_module

# Only tests import these from the package.
from .generator import (
    CancellationError,
    CodecNotSupportedError,
    ProcessingResult,
    _notify_file_result,
    failure_scope,
    generate_images,
    set_file_result_callback,
)
from .registry import get_processor_for
