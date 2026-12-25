---
title: HDR and Dolby Vision preview thumbnails for Plex, Jellyfin and Emby
heading: HDR and Dolby Vision preview thumbnails without washed-out or green frames
description: Fix washed-out or green HDR previews. This app tone-maps HDR10, HLG and Dolby Vision. Dolby Vision Profile 5 needs an NVIDIA or Intel GPU, or another GPU with Vulkan.
---

Media Preview Generator tone-maps HDR to SDR automatically, so thumbnails come out in normal colour. Nothing needs to be set per library. On NVIDIA, set `NVIDIA_DRIVER_CAPABILITIES=all` ([below](#nvidia-and-dolby-vision-profile-5)) so Dolby Vision Profile 5 has Vulkan to fall back on.

- HDR10, HLG and HDR10+ are tone-mapped to SDR. The algorithm is set in **Settings → Processing options → Thumbnails → HDR tone mapping**. The default is `hable`. The others are `reinhard`, `mobius`, `clip`, `gamma` and `linear`.
- Dolby Vision Profiles 7 and 8 carry an HDR10 layer, which is tone-mapped the same way.
- Dolby Vision Profile 5 has no HDR10 layer, so it needs a GPU that reads its Dolby Vision metadata. NVIDIA does it with CUDA when the container's FFmpeg has CUDA tone mapping with Dolby Vision support, as the FFmpeg in this app's image does. Intel does it with OpenCL through `/dev/dri`. AMD, and NVIDIA without CUDA tone mapping, need a hardware Vulkan driver in the container. A macOS worker node uses VideoToolbox tone mapping in the FFmpeg its installer brings. More in [HDR & Dolby Vision](guides.md#hdr--dolby-vision).

A Dolby Vision file that also carries an HDR10 or HLG layer is tone-mapped through that layer. A Dolby Vision file whose video declares an SDR curve (such as BT.709) and isn't Profile 5 is processed as plain SDR, with no tone mapping. Any other Dolby Vision file is treated as Profile 5.

If you stay on a server's built-in generator, HDR thumbnails can come out washed out or green. The [comparison](comparison.md) lists what each server does and links the sources. Jellyfin only tone-maps trickplay when tone mapping is on in its transcoding settings, so turn that on first.

## NVIDIA and Dolby Vision Profile 5

NVIDIA tone-maps Dolby Vision Profile 5 with CUDA, which works with the common `compute,video,utility` setting. If that fails for a file, the app retries it with Vulkan. NVIDIA's container toolkit only loads its Vulkan driver when the container asks for the `graphics` capability, so without it the retry is skipped and the file gets a green and purple tint. An FFmpeg without CUDA tone mapping (one you installed yourself) needs Vulkan for every Profile 5 file. So does the CPU: without `graphics`, Profile 5 files made on the CPU get the tint.

```bash
docker run -d \
  --gpus all \
  -e NVIDIA_VISIBLE_DEVICES=all \
  -e NVIDIA_DRIVER_CAPABILITIES=all \
  ...
  stevezzau/media_preview_generator:latest
```

In Docker Compose, set `NVIDIA_DRIVER_CAPABILITIES=all` under `environment:`. `compute,video,utility,graphics` also works. Restart the container after changing it.

If Vulkan is still missing, the Dashboard says what is missing, and **Settings → Processing options → GPU device tuning** shows the detail.

### NVIDIA graphics files missing from the container

The Dashboard shows this when CUDA works in the container but none of NVIDIA's graphics driver files reached it, even with `NVIDIA_DRIVER_CAPABILITIES=all`. Look for the files on the host, not in the container:

```bash
find / -xdev -name 'libGLX_nvidia.so*' 2>/dev/null
```

If it finds nothing, the host's NVIDIA driver was installed without its graphics part. Install the full driver.

If it finds them, the host's NVIDIA container setup isn't passing them in. Mount the files in yourself. In the lines below, replace `/usr/lib` with the folder `find` printed, and `595.99.02` (an example) with your driver version, the number at the end of `libGLX_nvidia.so.<version>`. First check that every file exists on the host:

```bash
ls /usr/lib/libGLX_nvidia.so.0 /usr/lib/libEGL_nvidia.so.0 /usr/lib/libnvidia-{glcore,glvkspirv,tls,eglcore,glsi}.so.595.99.02
```

Then add them to the container's `volumes:` in compose (or as `-v` options) and recreate it:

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

The log then says `Vulkan ready for Dolby Vision Profile 5 tone-mapping`. After a host driver update, change the version numbers to match. A file that doesn't exist on the host is created there as an empty folder, and Vulkan stays unavailable.

### NVIDIA on Windows (WSL2)

Under Docker Desktop on Windows, NVIDIA's driver gives the container CUDA but no Vulkan. Dolby Vision Profile 5 is tone-mapped with CUDA, so it needs nothing more. A file gets a green and purple tint when CUDA tone mapping fails for it or it is made on the CPU, because there is no Vulkan to use.

Credit text detection for Intro & Credits runs on Vulkan, and on the CPU without it. Mesa's Dozen driver runs Vulkan on the GPU through Direct3D 12. The image doesn't include it. These steps come from a user's working setup and aren't tested by this app. Dozen can't take Dolby Vision frames from CUDA, so Profile 5 keeps using CUDA with it.

Save this as `Dockerfile` next to your compose file:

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

In compose, build from it and give the container the Windows GPU device and the whole `/usr/lib/wsl` folder. Keep your other settings, including the NVIDIA GPU reservation for CUDA:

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

Mount all of `/usr/lib/wsl`. With only `/usr/lib/wsl/lib`, Dozen fails with `ID3D12DeviceFactory::CreateDevice failed`. Start it with `docker compose up -d --build`. The log then says `Vulkan ready for Dolby Vision Profile 5 tone-mapping: Microsoft Direct3D12 (NVIDIA ...)`, which means Vulkan works. To update the app, run `docker compose build --pull` and then `docker compose up -d`.

Intel and AMD need no extra step beyond passing `/dev/dri`, which also brings the Mesa Vulkan driver.

On the CPU, on an AMD GPU or on NVIDIA without CUDA tone mapping, the app can't tone-map Profile 5 without a hardware Vulkan driver. It logs a warning and extracts those frames untouched, so their thumbnails come out with a green and purple tint. If only a software Vulkan driver is found (the usual case on NVIDIA without the `graphics` capability), the bell menu also shows a notification. With no Vulkan at all, the log is the only sign. To report a problem, attach the output of `GET /api/system/vulkan/debug`. The Vulkan warning has a **Copy diagnostic bundle** button for it.

## Checking the result

- **Tools → Inspector** shows the published thumbnails for Plex, Emby or Jellyfin, frame by frame ([Inspector](multi-server.md#inspector-multi-server)).
- To redo files after fixing a setting, start a job with **Processing mode → Regenerate all**. Otherwise files with a current preview are skipped.
- If a file failed on the GPU and was redone on the CPU, the worker's card in the Dashboard **Workers** panel shows a yellow **CPU fallback** badge, and the job log gives the reason.

HDR files take a few times longer on a CPU worker, which tone-maps them in software. A CPU worker without hardware Vulkan also makes tinted Dolby Vision Profile 5 thumbnails. With GPU and CPU workers, the [routing rules](guides.md#routing-rules) send these files to a GPU worker.

## Limits

- Dolby Vision Profile 5 on NVIDIA falls back to Vulkan only with the `graphics` capability, as above.
- Without CUDA tone mapping, an Intel GPU on `/dev/dri` or a GPU that provides hardware Vulkan, Profile 5 thumbnails come out with a green and purple tint. That covers CPU-only hosts, Docker Desktop on macOS, AMD or Intel on Windows, and NVIDIA with an FFmpeg that lacks CUDA tone mapping and has no Vulkan driver.
- On a macOS worker node, Profile 5 files need the node's GPU. A CPU worker on that node fails them and says to add the GPU to a worker group in **Settings → Workers**.
- Thumbnails are SDR JPEGs.
- Dolby Vision Profile 5 is the slowest format to process ([FAQ](faq.md#why-is-cpu-usage-high-when-i-have-a-gpu-configured)).

See also [Plex previews and GPUs](plex-preview-thumbnails-gpu.md), [Faster Jellyfin trickplay](jellyfin-trickplay-gpu.md) and [Emby BIF thumbnails](emby-bif-thumbnails-gpu.md).
