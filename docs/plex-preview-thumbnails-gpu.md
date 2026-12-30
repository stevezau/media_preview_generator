---
title: "Plex preview thumbnails are slow: speed them up, or use a GPU"
heading: "Plex preview thumbnails: why they are slow and how to use a GPU"
description: Speed up Plex's CPU-only preview thumbnails with its own settings, or make them on an NVIDIA, Intel or AMD GPU in Docker.
redirect_from:
  - /plex-preview-thumbnails-slow/
---

Plex makes preview thumbnails on the CPU, so a large library can take days. Try [Plex's own settings](#speed-it-up-with-plexs-own-settings) first.

If that is not enough, run Media Preview Generator in Docker and [let your GPU make the previews](#use-a-gpu).

![Plex's web player mid-scrub, showing a preview thumbnail this app made](images/player-plex.webp)

*Tears of Steel, (CC) Blender Foundation \| mango.blender.org, [CC BY 3.0](https://creativecommons.org/licenses/by/3.0/).*

## Speed it up with Plex's own settings

Plex makes preview thumbnails inside Plex Media Server. It documents no GPU option and calls the job CPU-intensive ([Plex Support](https://support.plex.tv/articles/201697383-why-is-plex-using-my-cpu/)).

Once you turn them on, it takes a frame every 2 seconds, during scheduled maintenance and optionally as media is added. Plex warns that a large library can take "hours or even days" ([Plex Support](https://support.plex.tv/articles/202197528-video-preview-thumbnails/)).

1. Turn previews off for libraries that don't need them, such as home videos. The setting is in the advanced settings when you create or edit a library.
2. Check that key-frame-only extraction (`GenerateBIFKeyframesOnly`) is still on. It is on by default and "greatly speeds up processing and reduces CPU usage".
3. Raise the frame interval (`GenerateBIFFrameInterval`, in seconds) from 2 to 5 or 10. You get fewer thumbnails and coarser scrubbing.
4. Don't turn on "as a scheduled task and when media is added" right before a big import.

The settings in steps 2 and 3 are hidden. Restart Plex after changing them.

| Plex runs on | Where hidden settings are |
|---|---|
| Linux | `Preferences.xml` |
| Windows | The registry |
| macOS | A `.plist` file |

Plex documents them in [Advanced, Hidden Server Settings](https://support.plex.tv/articles/201105343-advanced-hidden-server-settings/).

## Use a GPU

Media Preview Generator decodes each video with FFmpeg on the GPU and writes the BIF file into the Plex config folder. Plex picks it up there.

A new import gets its previews without waiting for Plex's maintenance window. This app makes one thumbnail every 10 seconds by default, so compare speeds at the same interval ([comparison](comparison.md)).

Add your GPU to the `docker run` command. For NVIDIA:

```bash
  --gpus all \
  -e NVIDIA_VISIBLE_DEVICES=all \
  -e NVIDIA_DRIVER_CAPABILITIES=all \
```

For Intel or AMD:

```bash
  --device /dev/dri:/dev/dri \
```

[Getting started](getting-started.md#gpu-acceleration) has the `docker run` and Compose files, Unraid, Windows and macOS. A GPU in another machine can join as a [worker node](remote-nodes.md).

You can also run the whole app on that machine. It must reach Plex and have the Plex config folder mounted read-write.

### What Plex needs

- The Plex config folder (the one with `Cache`, `Media` and `Metadata`) mounted read-write at `/plex`. The [**Plex config folder** check](guides/previews-readiness.md#plex-config-folder) tells you if it is wrong.
- Your media, visible to the container. Read-only is enough for Plex.
- [Path mappings](reference.md#path-mappings), if Plex and the container see the media at different paths.
- In Plex, set **Settings → Library → Generate video preview thumbnails** to **Never**, so Plex doesn't repeat the work.

Then finish the setup:

1. Open `http://YOUR_IP:8080`.
2. Choose an access token.
3. Sign in to Plex in the setup wizard. Its last step makes the previews of one video, so you see that it works.

### Check the GPU is used

1. Open **Settings → Processing options → GPU device tuning** and find your GPU. If it is missing, the container can't see it: check the `--device` or `--gpus` flag, then the [troubleshooting table](guides.md#troubleshooting).
2. Start a job and watch the **Workers** panel on the Dashboard. A yellow **On CPU** badge means the CPU did that file, and the job log says why ([CPU fallback](guides.md#automatic-gpu--cpu-fallback)).
3. On the host, check that the GPU is busy.

For NVIDIA, this lists the processes using the GPU:

```bash
nvidia-smi
```

For Intel, this shows the video engine load. It comes with `intel-gpu-tools`:

```bash
intel_gpu_top
```

Test one video before a full library:

1. On the Dashboard, use **Process a file or folder** on one movie or episode.
2. Open the job and click **Open logs and files** to see each file's result or error.
3. Scrub the same video in Plex.

If the GPU is in a separate machine, check the mounts in [Offload preview generation](multi-server.md#offload-preview-generation-to-another-machine) first.

### Tuning

- Start with one worker in the GPU's group, then add more while you watch the load ([Worker configuration](getting-started.md#worker-configuration)).
- **FFmpeg threads per worker** limits each GPU worker's CPU threads (default 2, 0 = no cap). Lower it if the CPU is the bottleneck.
- **Settings → Processing options → Thumbnail interval** can be 1 to 60 seconds. It defaults to 10, and Plex's default is 2.
- On Unraid, mergerfs or JBOD shares, set **Processing order** to **Random** for a full scan or schedule, so workers read from different disks ([FAQ](faq.md#why-is-generation-slow-on-my-unraid-or-mergerfs-array)).
- An upgrade keeps the previews you have unless you [choose to redo them](faq.md#after-an-upgrade-will-files-be-redone).

### Limits

- It runs only in Docker and you use it through its web page. There is no command line ([Getting started](getting-started.md#prerequisites)).
- A file, folder or file-path webhook job can make previews before Plex has scanned the file, even while Plex is offline. Plex shows them once it has scanned it ([generation without waiting for Plex](multi-server.md#plex-generation-without-waiting-for-plex)).
- Previews and Intro & Credits can use the GPU.
- [Chapter thumbnails](guides.md#plex-chapter-thumbnails) are optional and off by default. They use the CPU and need Plex 1.43.4 or newer.
- Videos in a Plex Photo library [get previews too](faq.md#can-i-make-previews-for-videos-in-a-plex-photo-library) once you switch that library on.
