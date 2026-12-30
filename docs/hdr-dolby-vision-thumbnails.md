---
title: HDR and Dolby Vision preview thumbnails for Plex, Jellyfin and Emby
heading: HDR and Dolby Vision preview thumbnails without washed-out or green frames
description: Fix washed-out or green HDR previews. This app tone-maps HDR10, HLG and Dolby Vision. Profile 5 needs an NVIDIA, Intel or Apple silicon GPU, or Vulkan.
---

Media Preview Generator tone-maps HDR to SDR (standard dynamic range) automatically. There is no per-library setting. On NVIDIA, set `NVIDIA_DRIVER_CAPABILITIES=all` ([below](#nvidia-and-dolby-vision-profile-5)).

| Format | What happens |
|---|---|
| HDR10, HLG, HDR10+ | Tone-mapped to SDR. |
| Dolby Vision Profile 7 or 8 | Tone-mapped through its HDR10 or HLG layer. |
| Dolby Vision that declares an SDR curve (such as BT.709), not Profile 5 | Processed as plain SDR. |
| Any other Dolby Vision | Treated as Profile 5, which needs a GPU. |

Pick the tone-map algorithm in **Settings → Processing options → Thumbnails → HDR tone mapping**: `hable` (default), `reinhard`, `mobius`, `clip`, `gamma` or `linear`.

| GPU | Profile 5 is tone-mapped with |
|---|---|
| NVIDIA | CUDA, with Vulkan as the fallback. |
| Intel | OpenCL through `/dev/dri`. |
| AMD | A hardware Vulkan driver in the container. |
| Apple silicon (macOS worker node) | VideoToolbox. |

On NVIDIA, this app's image has the CUDA tone mapping Profile 5 needs. An FFmpeg without it uses Vulkan instead. On a macOS worker node, the installer brings FFmpeg, and if VideoToolbox tone mapping is missing the log says how to reinstall it.

Plex's own generator can make HDR thumbnails washed out or green. So can Jellyfin's when tone mapping is off in its transcoding settings. The [comparison](comparison.md) lists what each server does.

## NVIDIA and Dolby Vision Profile 5

CUDA tone mapping works with the common `compute,video,utility` setting. If it fails for a file, the app retries with Vulkan. NVIDIA's container toolkit loads Vulkan only with the `graphics` capability, so without it that file gets a green and purple tint.

Profile 5 files made on the CPU always have the tint. So do those made with an FFmpeg without CUDA tone mapping and no Vulkan.

### Set the NVIDIA capability with docker run

```bash
docker run -d \
  --gpus all \
  -e NVIDIA_VISIBLE_DEVICES=all \
  -e NVIDIA_DRIVER_CAPABILITIES=all \
  ...
  stevezzau/media_preview_generator:latest
```

### Set the NVIDIA capability in Docker Compose

```yaml
    environment:
      - NVIDIA_DRIVER_CAPABILITIES=all
```

`compute,video,utility,graphics` also works. Recreate the container after changing it.

If Vulkan is still missing, the Dashboard says why, and **Settings → Processing options → GPU device tuning** shows the detail.

### NVIDIA graphics files missing from the container

The Dashboard shows this when CUDA works in the container but none of NVIDIA's graphics driver files reached it. It can happen even with `NVIDIA_DRIVER_CAPABILITIES=all`.

Look for the files on the host, not in the container:

```bash
find / -xdev -name 'libGLX_nvidia.so*' 2>/dev/null
```

If it finds nothing, the host's NVIDIA driver was installed without its graphics part. Install the full driver.

If it finds them, the host's NVIDIA container setup isn't passing them in. Mount the files yourself:

1. In the commands below, replace `/usr/lib` with the folder `find` printed.
2. Replace `595.99.02` with your driver version, the number at the end of `libGLX_nvidia.so.<version>`.
3. Check that every file exists on the host:

   ```bash
   ls /usr/lib/libGLX_nvidia.so.0 /usr/lib/libEGL_nvidia.so.0 /usr/lib/libnvidia-{glcore,glvkspirv,tls,eglcore,glsi}.so.595.99.02
   ```

4. Add the files to the container's `volumes:` in compose (or as `-v` options):

   ```yaml
       volumes:
         - /usr/lib/libGLX_nvidia.so.0:/usr/lib/x86_64-linux-gnu/libGLX_nvidia.so.0:ro
         - /usr/lib/libEGL_nvidia.so.0:/usr/lib/x86_64-linux-gnu/libEGL_nvidia.so.0:ro
         - /usr/lib/libnvidia-glcore.so.595.99.02:/usr/lib/x86_64-linux-gnu/libnvidia-glcore.so.595.99.02:ro
         - /usr/lib/libnvidia-glvkspirv.so.595.99.02:/usr/lib/x86_64-linux-gnu/libnvidia-glvkspirv.so.595.99.02:ro
         - /usr/lib/libnvidia-tls.so.595.99.02:/usr/lib/x86_64-linux-gnu/libnvidia-tls.so.595.99.02:ro
         - /usr/lib/libnvidia-eglcore.so.595.99.02:/usr/lib/x86_64-linux-gnu/libnvidia-eglcore.so.595.99.02:ro
         - /usr/lib/libnvidia-glsi.so.595.99.02:/usr/lib/x86_64-linux-gnu/libnvidia-glsi.so.595.99.02:ro
   ```

5. Recreate the container.

The log then says `Vulkan ready for Dolby Vision Profile 5 tone-mapping`.

After a host driver update, change the version numbers to match. A file that doesn't exist on the host is created there as an empty folder, and Vulkan stays unavailable.

### NVIDIA on Windows (WSL2)

Under Docker Desktop on Windows, NVIDIA's driver gives the container CUDA but no Vulkan. Profile 5 uses CUDA, so it needs nothing more. A file gets a green and purple tint only when CUDA tone mapping fails for it or it is made on the CPU.

#### Run credit text detection on the GPU under WSL2

This is optional. Intro & Credits reads on-screen credit text with Vulkan, or on the CPU without it. Mesa's Dozen driver (Vulkan over Direct3D 12) lets it use the GPU. These steps come from a user's working setup and aren't tested by this app.

1. Save this as `Dockerfile` next to your compose file:

   ```dockerfile
   FROM stevezzau/media_preview_generator:latest

   RUN apt-get update \
       && DEBIAN_FRONTEND=noninteractive apt-get install -y software-properties-common \
       && add-apt-repository -y ppa:kisak/kisak-mesa \
       && apt-get update \
       && DEBIAN_FRONTEND=noninteractive apt-get install -y mesa-vulkan-drivers \
       && rm -rf /var/lib/apt/lists/*

   ENV VK_DRIVER_FILES=/usr/share/vulkan/icd.d/dzn_icd.json
   ENV LD_LIBRARY_PATH=/usr/lib/wsl/lib:${LD_LIBRARY_PATH}
   ```

2. In compose, build from it and add the Windows GPU device and the `/usr/lib/wsl` folder. Keep your other settings, including the NVIDIA GPU reservation for CUDA.

   ```yaml
   services:
     media-preview-generator:
       build: .
       image: media-preview-generator-dozen
       devices:
         - /dev/dxg:/dev/dxg
       volumes:
         - /usr/lib/wsl:/usr/lib/wsl:ro
   ```

3. Start it:

   ```bash
   docker compose up -d --build
   ```

The log then says `Vulkan ready for Dolby Vision Profile 5 tone-mapping: Microsoft Direct3D12 (NVIDIA ...)`, which means Vulkan works.

Mount all of `/usr/lib/wsl`. With only `/usr/lib/wsl/lib`, Dozen fails with `ID3D12DeviceFactory::CreateDevice failed`.

To update the app with this setup:

```bash
docker compose build --pull
docker compose up -d
```

#### Intel and AMD Vulkan

Pass `/dev/dri` to the container. The image already has the Mesa Vulkan driver.

#### If Vulkan is still missing

The app logs a warning when a Profile 5 file needs a hardware Vulkan driver and has none. If only a software Vulkan driver is found, the bell also shows a notification.

To report a problem, use **Copy diagnostic bundle** on the Vulkan warning, or attach the output of `GET /api/system/vulkan/debug`.

## Checking the result

- **Tools → Inspector** shows the published thumbnails for Plex, Emby or Jellyfin, frame by frame ([Inspector](multi-server.md#inspector-multi-server)).
- After fixing a setting, start a job with **Processing mode → Regenerate all**. Otherwise files that already have a preview are skipped.
- If a file failed on the GPU and was redone on the CPU, its worker card under **Workers** on the Dashboard shows a yellow **On CPU** badge. The job log gives the reason.

HDR files are slower on a CPU worker. With both GPU and CPU workers, the [routing rules](guides.md#routing-rules) send Dolby Vision Profile 5 files to a GPU worker. **HDR prefers a GPU** does much the same for HDR, and is off by default.

## Limits

- Profile 5 thumbnails have a green and purple tint without CUDA tone mapping, an Intel GPU on `/dev/dri` or a GPU with hardware Vulkan. That includes CPU-only hosts, Docker Desktop on macOS, and AMD or Intel GPUs on Windows.
- On a macOS worker node, Profile 5 files need the node's GPU. A CPU worker on that node fails them. Add the node's GPU to a worker group in **Settings → Workers**.
- Thumbnails are SDR JPEGs.
- Dolby Vision Profile 5 is the slowest format to process ([FAQ](faq.md#why-is-cpu-usage-high-when-i-have-a-gpu-configured)).

See also [Plex previews and GPUs](plex-preview-thumbnails-gpu.md), [Slow Jellyfin trickplay](jellyfin-trickplay-gpu.md) and [Emby BIF thumbnails](emby-bif-thumbnails-gpu.md).
