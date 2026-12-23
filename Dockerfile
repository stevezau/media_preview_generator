# =============================================================================
# Build stages: `toolchain` (compiler + Python, shared), `model` (the credit
# text detection model) and `builder` (dependency and app wheels)
# =============================================================================
FROM linuxserver/ffmpeg:8.1.2-cli-ls73 AS toolchain

# Build-time only: compiler toolchain + Python + git (for setuptools-scm)
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
    gcc musl-dev python3 python3-pip git && \
    rm -rf /var/lib/apt/lists/*

ENV PIP_BREAK_SYSTEM_PACKAGES=1

# Build a separate CPU-only analyzer. It carries the optimized loudnorm code
# while leaving both GPU-capable FFmpeg binaries used for preview generation
# untouched. The build runs natively for the requested target architecture.
FROM toolchain AS ffmpeg-loudness-builder
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
      make g++ nasm pkg-config xz-utils patch curl ca-certificates \
      zlib1g-dev libbz2-dev liblzma-dev && \
    rm -rf /var/lib/apt/lists/*
COPY docker/ffmpeg-loudness/build.sh docker/ffmpeg-loudness/ebur128.patch docker/ffmpeg-loudness/README.md /tmp/ffmpeg-loudness/
ARG FFMPEG_LOUDNESS_JOBS=4
RUN chmod +x /tmp/ffmpeg-loudness/build.sh && \
    FFMPEG_LOUDNESS_JOBS="$FFMPEG_LOUDNESS_JOBS" /tmp/ffmpeg-loudness/build.sh

# Credit text models (Intro & Credits): PP-OCRv4 detection from the pinned rapidocr_onnxruntime 1.4.4 wheel
# and PP-OCRv5 Latin, Chinese/Japanese and Korean recognition from RapidOCR's model repository at a pinned tag, all
# verified by sha256 (scripts/fetch_textdet_model.py). A stage of its own, so an edit to the fetch script never
# invalidates the dependency wheel cache (Layer A), and BuildKit fetches it while the wheels build.
FROM toolchain AS model
COPY scripts/fetch_textdet_model.py /tmp/fetch_textdet_model.py
RUN python3 /tmp/fetch_textdet_model.py --out /models

# Voice activity model (Plex subtitle auto-sync): Silero VAD v4 from the upstream repository at its v4.0 tag, verified
# by sha256 (scripts/fetch_voice_model.py). A stage of its own, like `model`, so neither fetch script invalidates the
# other's cache or the dependency wheels.
FROM toolchain AS voice-model
COPY scripts/fetch_voice_model.py /tmp/fetch_voice_model.py
RUN python3 /tmp/fetch_voice_model.py --out /models

# Lets a file check on an Intel GPU count damaged frames (docker/vacheck/vacheck.c).
FROM toolchain AS vacheck
COPY docker/vacheck/vacheck.c /tmp/vacheck.c
RUN apt-get update && apt-get install -y --no-install-recommends libc6-dev && \
    gcc -shared -fPIC -O2 -Wall -o /vacheck.so /tmp/vacheck.c -ldl

FROM toolchain AS builder
WORKDIR /build

# ---------------------------------------------------------------------------
# Layer A: pre-cache DEPENDENCY wheels via a stub package.
#
# This layer is keyed only on pyproject.toml. Without the split, every
# Python source change at the next layer would invalidate the wheel cache
# and force pip to rebuild ~50 dep wheels (Flask, plexapi, APScheduler,
# gunicorn, transitive deps) from scratch — adding 30-60s per build job
# (×4 parallel jobs in CI = ~30-60s wall-clock per push).
#
# The stub uses setuptools-scm's fallback_version so no git history is
# needed for this layer; the real version gets stamped at Layer B below.
# ---------------------------------------------------------------------------
COPY pyproject.toml ./
RUN mkdir -p media_preview_generator && \
    touch media_preview_generator/__init__.py && \
    SETUPTOOLS_SCM_PRETEND_VERSION_FOR_MEDIA_PREVIEW_GENERATOR=0.0.0 \
      pip3 wheel --wheel-dir=/wheels --no-cache-dir . && \
    # Drop the stub app wheel — Layer B builds the real one.
    rm -f /wheels/media_preview_generator-*.whl && \
    rm -rf media_preview_generator

# ---------------------------------------------------------------------------
# Layer B: build the APP wheel only, reusing the cached deps above.
#
# --no-deps tells pip to skip dep resolution (already pre-built).
# Source-only changes invalidate just this layer (~5-10s of work),
# keeping iteration speed high.
#
# The version ARG is declared just before its only use: every RUN after an ARG
# sees it as an environment variable, and CI passes a new version on every
# build, so declared any earlier it would invalidate Layer A's cache each time.
# ---------------------------------------------------------------------------
COPY media_preview_generator/ ./media_preview_generator/
ARG SETUPTOOLS_SCM_PRETEND_VERSION=""
RUN if [ -n "$SETUPTOOLS_SCM_PRETEND_VERSION" ]; then \
      SETUPTOOLS_SCM_PRETEND_VERSION_FOR_MEDIA_PREVIEW_GENERATOR=$SETUPTOOLS_SCM_PRETEND_VERSION \
      pip3 wheel --wheel-dir=/wheels --no-cache-dir --no-deps .; \
    else \
      pip3 wheel --wheel-dir=/wheels --no-cache-dir --no-deps .; \
    fi

# =============================================================================
# Runtime stage — lean production image (no compiler toolchain)
# =============================================================================
FROM linuxserver/ffmpeg:8.1.2-cli-ls73

# Runtime dependencies.  Split into two apt passes because we add two
# third-party repos before pulling jellyfin-ffmpeg + newer Intel drivers.
#
# GPU drivers for hardware acceleration:
# - Intel: intel-media-va-driver-non-free (modern Gen 8+), i965-va-driver (legacy Gen 5-9).
#   Ubuntu Noble ships 24.1.0 which is 18 months old and missing DG2
#   (Arc Alchemist) fixes.  We pull 25.x from Intel's graphics apt repo
#   on amd64 to get working VAAPI on Arc A380/A750/A770 + modern iGPUs.
# - AMD: mesa-va-drivers (AMD GPUs via VAAPI)
# - ARM/VideoCore: mesa-va-drivers (Mali GPUs, Raspberry Pi)
# - mesa-vulkan-drivers: Mesa's Vulkan ICDs (Intel ANV, AMD RADV, llvmpipe).
#   Used by libplacebo DV5 tone mapping on NVIDIA and AMD.  (Intel DV5 uses
#   tonemap_opencl via intel-opencl-icd instead — libplacebo+Vulkan+Intel
#   VAAPI has an upstream interop bug that returns VK_ERROR_OUT_OF_DEVICE_MEMORY
#   on both iGPU and Arc discrete inside containers.  See issue #212.)
# - intel-opencl-icd: Intel's OpenCL runtime for DV5 tone mapping via
#   tonemap_opencl (Jellyfin-ffmpeg's patched DV-aware code path).
# - libvpl2 / libmfx-gen1: Intel oneVPL runtime (QSV).
# - libva2, libva-drm2: VA-API libraries
# - vainfo: Tool to test/verify VA-API functionality
# - pciutils: Provides lspci for better GPU naming
# - git: For version detection (version_check.get_git_commit_sha) when /app is a git checkout
# - mediainfo: For media file metadata
#
# ffmpeg: we ship jellyfin-ffmpeg (8.1.2) as /usr/lib/jellyfin-ffmpeg/ffmpeg.
# The base image also has an 8.1.2 build at /usr/local/bin/ffmpeg which we
# leave in place as a fallback (our code defaults to the Jellyfin binary
# because it carries the DV RPU-aware tonemap_opencl patches upstream lacks).
#
# Both must stay >= 8.1.2: earlier builds are vulnerable to CVE-2026-8461
# ("PixelSmash"), a heap OOB write in the MagicYUV decoder reachable from
# ordinary preview generation on an untrusted library file.  jellyfin-ffmpeg7
# is NOT an option -- it stopped at 7.1.4-3 (2026-06-06), before the fix.
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
      mediainfo python3 python3-pip gosu pciutils git curl gnupg ca-certificates \
      mesa-va-drivers mesa-vulkan-drivers libva2 libva-drm2 vainfo \
      zlib1g libbz2-1.0 liblzma5 && \
    if [ "$(dpkg --print-architecture)" = "amd64" ]; then \
      # Jellyfin apt repo (Ubuntu Noble) for jellyfin-ffmpeg8.
      # --retry-all-errors so a flaky HTTP 403 from the repo (seen
      # intermittently in CI) is retried instead of failing the build.
      curl -fsSL --retry 5 --retry-delay 3 --retry-all-errors --retry-connrefused \
        https://repo.jellyfin.org/jellyfin_team.gpg.key \
        | gpg --dearmor -o /usr/share/keyrings/jellyfin.gpg && \
      printf 'Types: deb\nURIs: https://repo.jellyfin.org/ubuntu\nSuites: noble\nComponents: main\nArchitectures: amd64\nSigned-By: /usr/share/keyrings/jellyfin.gpg\n' \
        > /etc/apt/sources.list.d/jellyfin.sources && \
      # Intel graphics apt repo (Ubuntu Noble) for newer VAAPI + OpenCL
      curl -fsSL --retry 5 --retry-delay 3 --retry-all-errors --retry-connrefused \
        https://repositories.intel.com/gpu/intel-graphics.key \
        | gpg --dearmor -o /usr/share/keyrings/intel-graphics.gpg && \
      echo "deb [arch=amd64 signed-by=/usr/share/keyrings/intel-graphics.gpg] https://repositories.intel.com/gpu/ubuntu noble unified" \
        > /etc/apt/sources.list.d/intel-graphics.list && \
      apt-get update && \
      apt-get install -y --no-install-recommends \
        jellyfin-ffmpeg8 \
        intel-media-va-driver-non-free \
        i965-va-driver \
        libmfx-gen1 \
        libvpl2 \
        intel-opencl-icd \
        ocl-icd-libopencl1; \
    fi && \
    apt-get clean && \
    rm -rf /var/lib/apt/lists/*

# Install pre-built wheels from builder (no compiler needed)
COPY --from=builder /wheels /tmp/wheels
ENV PIP_BREAK_SYSTEM_PACKAGES=1
RUN pip3 install --no-cache-dir --no-index /tmp/wheels/*.whl \
    --ignore-installed blinker && \
    rm -rf /tmp/wheels

# The dedicated patched binary is used only for Plex loudness analysis.
COPY --from=ffmpeg-loudness-builder /opt/ffmpeg-loudness /opt/ffmpeg-loudness
RUN /opt/ffmpeg-loudness/bin/ffmpeg -version >/dev/null

# The fetch scripts write each model under the name the app looks for, so the folders are copied whole. The text
# models are loaded only by the credit text detection helper process (markers/credits/textdet_helper.py), the voice
# model only by the voice activity helper process (voice/helper.py).
COPY --from=model /models/ /app/models/
COPY --from=voice-model /models/ /app/models/
COPY --from=vacheck /vacheck.so /usr/local/lib/mpg-vacheck.so

# Replace init-adduser with clean version (no branding)
COPY docker-init-user.sh /etc/s6-overlay/s6-rc.d/init-adduser/run
RUN chmod +x /etc/s6-overlay/s6-rc.d/init-adduser/run

# /dev/dri/by-path/ fixup — Intel NEO (OpenCL) enumerates GPUs only via
# /dev/dri/by-path, and NVIDIA Container Toolkit populates that directory
# only for NVIDIA cards.  On mixed Intel+NVIDIA containers the Intel GPU
# is invisible to OpenCL without this (VAAPI still works).  Idempotent /
# no-op on single-vendor and bare-metal setups.
COPY docker-init-dri-by-path.sh /etc/s6-overlay/s6-rc.d/init-dri-by-path/run
RUN chmod +x /etc/s6-overlay/s6-rc.d/init-dri-by-path/run && \
    echo oneshot > /etc/s6-overlay/s6-rc.d/init-dri-by-path/type && \
    echo /etc/s6-overlay/s6-rc.d/init-dri-by-path/run \
        > /etc/s6-overlay/s6-rc.d/init-dri-by-path/up && \
    mkdir -p /etc/s6-overlay/s6-rc.d/init-dri-by-path/dependencies.d && \
    touch /etc/s6-overlay/s6-rc.d/init-dri-by-path/dependencies.d/init-adduser && \
    touch /etc/s6-overlay/s6-rc.d/init-device-perms/dependencies.d/init-dri-by-path && \
    touch /etc/s6-overlay/s6-rc.d/user/contents.d/init-dri-by-path

# Set working directory
WORKDIR /app

# Build metadata (optional; set via --build-arg in CI). Declared here, after the apt layers, because every RUN after
# an ARG is rebuilt when its value changes, and GIT_SHA changes every commit.
ARG GIT_BRANCH=unknown
ARG GIT_SHA=unknown
ARG BUILD_DATE=unknown

# Published image name baked in at build time. CI passes one of:
#   - stevezzau/plex_generate_vid_previews  (deprecated mirror; banner fires)
#   - stevezzau/media_preview_generator     (canonical name; no banner)
#   - local                                  (dev / unset; no banner)
# The runtime reads $DOCKER_IMAGE_NAME and surfaces an in-app deprecation
# notification when it matches the deprecated name.
ARG DOCKER_IMAGE_NAME=local

# Expose build metadata to the app (non-secret)
ENV GIT_BRANCH=${GIT_BRANCH} \
    GIT_SHA=${GIT_SHA} \
    BUILD_DATE=${BUILD_DATE} \
    DOCKER_IMAGE_NAME=${DOCKER_IMAGE_NAME}

# Copy application source (needed for Flask templates and static files)
COPY pyproject.toml ./
COPY media_preview_generator/ ./media_preview_generator/

# Copy wrapper script
COPY wrapper.sh /app/wrapper.sh
RUN chmod +x /app/wrapper.sh

# Persist build metadata as a JSON artifact too — startup logs read this
# alongside the env vars so a tag-drift incident is grep-able from
# `docker logs` ("Build: ..."). Falls back gracefully when build args
# aren't supplied.
RUN printf '{"branch": "%s", "sha": "%s", "built": "%s"}\n' \
        "${GIT_BRANCH}" "${GIT_SHA}" "${BUILD_DATE}" \
        > /app/build_info.json

# Default PUID/PGID (override with environment variables)
ENV PUID=1000 \
    PGID=1000 \
    ATTACHED_DEVICES_PERMS="/dev/dri -type c"

# Tell s6-overlay to preserve environment variables
ENV S6_KEEP_ENV=1

# Web UI port only. A node (MODE=node) is published with -p 9494:9494 instead: with a second exposed port, reverse
# proxies that route to a container's only exposed port (nginx-proxy given just VIRTUAL_HOST) pick port 80 -> 502.
EXPOSE 8080

# Health check for the web UI (WEB_PORT), or for a node's /v1/health (NODE_PORT) when MODE=node
# Uses python3 stdlib instead of curl (one fewer binary dependency).
# exec replaces the shell so Docker kills the Python process on timeout (no orphans).
# timeout=5 ensures the process exits if the server is unresponsive.
# `or`, not get()'s default: an empty NODE_PORT/WEB_PORT is the default port. A node reads its port and host as the
# node's server does (nodes/server/wsgi.py): FILE__NODE_PORT's file, else NODE_PORT, else FILE__AGENT_PORT's file,
# else AGENT_PORT; FILE__NODE_HOST's file, else NODE_HOST. It is asked where it listens: with --network host,
# NODE_HOST may be one address only. Waitress takes :: as IPv6 only, so that one is asked on ::1.
HEALTHCHECK --interval=30s --timeout=10s --start-period=15s --retries=3 \
    CMD exec python3 -c "import urllib.request, os; e = os.environ; node = (e.get('MODE') or '').strip().lower() == 'node'; read = lambda n: (open(e['FILE__' + n], encoding='utf-8-sig').read().strip() if node and e.get('FILE__' + n) else '') or e.get(n, '').strip(); port = read('NODE_PORT') or read('AGENT_PORT') or '9494'; host = read('NODE_HOST') if node else 'localhost'; host = {'': '127.0.0.1', '0.0.0.0': '127.0.0.1', '::': '::1'}.get(host, host); urllib.request.urlopen('http://' + ('[' + host + ']' if ':' in host else host) + ':' + (port + '/v1/health' if node else (e.get('WEB_PORT') or '8080') + '/api/health'), timeout=5)"

# Our own labels: without these the image shows linuxserver/ffmpeg's, inherited from the base (#428). Last, because
# GIT_SHA changes every commit and a changed LABEL rebuilds every layer after it.
ARG SETUPTOOLS_SCM_PRETEND_VERSION=""
LABEL maintainer="stevezau" \
      build_version="Media Preview Generator ${SETUPTOOLS_SCM_PRETEND_VERSION} (${GIT_SHA})" \
      org.opencontainers.image.title="Media Preview Generator" \
      org.opencontainers.image.description="GPU previews, intro/credits and shared results for Plex, Emby and Jellyfin" \
      org.opencontainers.image.authors="stevezau" \
      org.opencontainers.image.vendor="stevezau" \
      org.opencontainers.image.licenses="MIT" \
      org.opencontainers.image.url="https://mediapreviewgenerator.dev" \
      org.opencontainers.image.documentation="https://mediapreviewgenerator.dev" \
      org.opencontainers.image.source="https://github.com/stevezau/media_preview_generator" \
      org.opencontainers.image.version="${SETUPTOOLS_SCM_PRETEND_VERSION}" \
      org.opencontainers.image.revision="${GIT_SHA}" \
      org.opencontainers.image.ref.name="${GIT_BRANCH}" \
      org.opencontainers.image.created="${BUILD_DATE}"

# Use LinuxServer's /init for PUID/PGID handling
ENTRYPOINT ["/init", "/app/wrapper.sh"]

# Web UI only; configure via the browser at http://<host>:<port>
CMD []
