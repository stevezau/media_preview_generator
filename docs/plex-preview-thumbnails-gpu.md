---
title: "Plex preview thumbnails are slow: speed them up, or use a GPU"
heading: "Plex preview thumbnails: why they are slow and how to use a GPU"
description: Speed up Plex's CPU-only preview thumbnails with its own settings, or make them on an NVIDIA, Intel or AMD GPU in Docker.
redirect_from:
  - /plex-preview-thumbnails-slow/
---

Try Plex's own settings first. If they are not enough, run Media Preview Generator in Docker and let your GPU make the previews.

![Plex's web player mid-scrub, showing a preview thumbnail this app made](images/player-plex.webp)

*Tears of Steel, (CC) Blender Foundation \| mango.blender.org, [CC BY 3.0](https://creativecommons.org/licenses/by/3.0/).*

## Speed it up with Plex's own settings

Plex makes preview thumbnails inside Plex Media Server, on the CPU. It documents no GPU option and calls the job CPU-intensive ([Plex Support](https://support.plex.tv/articles/201697383-why-is-plex-using-my-cpu/)). It grabs a frame every 2 seconds by default, during its scheduled maintenance. Plex warns that a large library can take "hours or even days" ([Plex Support](https://support.plex.tv/articles/202197528-video-preview-thumbnails/)).

1. Limit it to the libraries that need it. Preview generation can be turned off per library, in the advanced settings when you create or edit the library. Home videos and rarely watched libraries may not need previews.
2. Keep key-frame-only extraction on. `GenerateBIFKeyframesOnly` "greatly speeds up processing and reduces CPU usage" and is on by default. Check that nobody turned it off.
3. Raise the frame interval. `GenerateBIFFrameInterval` sets the seconds between thumbnails. Going from 2 to 5 or 10 means far fewer frames and coarser scrubbing.
4. Don't turn on "as a scheduled task and when media is added" right before a big import. Plex's other choices are "never" and "as a scheduled task".

Both settings in steps 2 and 3 are hidden settings. They live in `Preferences.xml` on Linux, the registry on Windows and a `.plist` file on macOS. Restart Plex after changing them. Plex documents them in [Advanced, Hidden Server Settings](https://support.plex.tv/articles/201105343-advanced-hidden-server-settings/), last modified 8 December 2022, so they may behave differently on a current release.

If that is fast enough, you need nothing else.

## Use a GPU

Media Preview Generator decodes each video with FFmpeg on the GPU and writes the BIF file into the Plex config folder. Plex then serves it as if Plex had made it. It works per file, so a new import gets its previews without waiting for Plex's maintenance window. It defaults to one frame every 10 seconds, so compare speeds at the same interval ([comparison](comparison.md)).

Pass the GPU through to the container:

- NVIDIA: `--gpus all` with `NVIDIA_DRIVER_CAPABILITIES=all`. Use `all`: it includes the `graphics` capability that Dolby Vision Profile 5 falls back on ([HDR and Dolby Vision thumbnails](hdr-dolby-vision-thumbnails.md)).
- Intel or AMD: `--device /dev/dri`.

The full `docker run` and Compose files, Unraid, `/dev/dri` permissions, and what works on Windows, macOS and with no GPU are in [Getting started](getting-started.md#gpu-acceleration). A GPU in another machine joins as a [worker node](remote-nodes.md). You can also run the whole app there, if it can reach Plex over the network and has the Plex config folder mounted read-write.

### What Plex needs

- The Plex config folder mounted read-write at `/plex`. It is the folder that contains `Cache`, `Media` and `Metadata`. A read-only mount blocks every write, and the **Plex config folder** check in [Setup Health](guides/previews-readiness.md#plex-config-folder) tells you if it is wrong.
- The media, visible to the container. Read-only is fine for Plex.
- [Path mappings](reference.md#path-mappings) if Plex and the container see the media at different paths.
- **Settings → Library → Generate video preview thumbnails** in Plex set to **Never**, so Plex doesn't repeat the work.

Then open `http://YOUR_IP:8080`, sign in with the access token saved in `auth.json` in your app config folder (or your own, set with `WEB_AUTH_TOKEN`), and sign in to Plex in the setup wizard.

### Check the GPU is used

1. **Settings → Workers** lists every GPU the container found, and **Settings → Processing options → GPU device tuning** shows each with its name and type. If yours is missing, the container can't see it. Check the `--device` or `--gpus` flag, then the [troubleshooting table](guides.md#troubleshooting).
2. Start a job and watch the **Workers** panel on the Dashboard. A yellow **CPU fallback** badge means no GPU could do that file, so the CPU did. The job log says why ([CPU fallback](guides.md#automatic-gpu--cpu-fallback)).
3. On the host, `nvidia-smi` lists the processes using an NVIDIA GPU, and `intel_gpu_top` (from `intel-gpu-tools`) shows Intel video engine load.

Before a full library, use **Process a file or folder** on the Dashboard to process one movie or episode. Open its **Job details** to see each server's result (**Open logs and files** shows the saved result or error for each file), then scrub the same video in Plex. For a separate GPU machine, check the mounts in [Offload preview generation](multi-server.md#offload-preview-generation-to-another-machine) first.

### Tuning

- Start with one worker in the GPU's group, then raise it while watching load ([Worker configuration](getting-started.md#worker-configuration)).
- **FFmpeg threads per worker** (default 2, 0 = no cap) limits the CPU threads each worker on that GPU may use. Lower it if the CPU is the bottleneck.
- **Settings → Processing options → Thumbnail interval** defaults to 10 seconds (1 to 60). Plex's default is 2 seconds.
- On unRAID, mergerfs or JBOD shares, set **Processing order → Random** when you start a full scan or create a schedule, so workers read from different disks ([FAQ](faq.md#why-is-generation-slow-on-my-unraid-or-mergerfs-array)).
- After an upgrade improves previews, the ones you have are kept unless you choose to redo them. See [After an upgrade, will files be redone?](faq.md#after-an-upgrade-will-files-be-redone)

### Limits

- It runs only in Docker and is used through its web UI. There is no command line ([Getting started](getting-started.md#prerequisites)).
- File and folder jobs and path-based webhooks can make previews before Plex scans a file, including while Plex is offline. Plex has to scan the file before it can serve the preview, so new files are retried ([generation without waiting for Plex](multi-server.md#plex-generation-without-waiting-for-plex), [retry queue](multi-server.md#slow-backoff-retry-queue)).
- GPU acceleration applies to previews. Optional [chapter thumbnails](guides.md#plex-chapter-thumbnails) use the CPU, are off by default and support Plex 1.43.4 or newer.
