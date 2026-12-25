---
title: Emby preview thumbnails (BIF) with GPU acceleration
heading: Emby preview thumbnails (BIF) with GPU acceleration
description: Emby's thumbnail extraction has no GPU option. Media Preview Generator makes Emby BIF files on a GPU and saves
  them next to each video.
---

Run Media Preview Generator in Docker with your GPU passed through. It decodes each video with FFmpeg on an NVIDIA, Intel or AMD GPU, saves `<video name>-320-10.bif` next to the video (the file name Emby uses when it saves previews into media folders) and tells Emby to pick it up. The container needs write access to the media folder.

![Emby's web player mid-scrub, showing a preview thumbnail this app made](images/player-emby.webp)

*Tears of Steel, (CC) Blender Foundation \| mango.blender.org, [CC BY 3.0](https://creativecommons.org/licenses/by/3.0/).*

## Setup

1. Run the container with your GPU passed through ([Getting started](getting-started.md#gpu-acceleration)). Then add a GPU worker group in **Settings → Workers**. To use a GPU in another machine, add it as a [worker node](remote-nodes.md).
2. Mount the media folder read-write. The BIF is written beside each video, so a `:ro` mount makes every write fail with "Read-only file system". Set `PUID` and `PGID` to a user that can write there, or writes fail with "permission denied". Emby doesn't need the `/plex` mount.
3. Add the Emby server in the setup wizard or under **Servers**, with the server URL plus a username and password, or an API key.
4. Add path mappings if Emby and the container see the media at different paths ([Path mappings](reference.md#path-mappings)).
5. Open the server's **Setup Health** tab. It recommends turning off Emby's own scan-time thumbnail extraction and chapter-image extraction, so Emby doesn't repeat the work, and turning on real-time monitoring, so new files are noticed quickly. Each is one click ([details](guides/previews-readiness.md#vendor-extraction)).

Before a full library, use **Process a file or folder** on the Dashboard to process one movie or episode, check the server's result in **Job details**, and scrub the video in Emby. For a separate GPU machine, check the mounts in [Offload preview generation](multi-server.md#offload-preview-generation-to-another-machine) first.

## What happens to each file

1. A trigger arrives: a webhook, a schedule, a Recently added poll or a manual pick.
2. FFmpeg decodes the file on a GPU worker, then scales it and tone-maps HDR there. If the GPU can't decode the file, your other GPUs try it, then the CPU.
3. The frames are packed into `<video name>-<width>-<interval>.bif` next to the video. Width defaults to 320 and the interval to 10 seconds.
4. The app tells Emby the file changed.

A small `.bif.meta` file next to it records the source file's size and modification time. Later triggers skip files whose BIF is current and redo files that were replaced ([smart dedup](multi-server.md#smart-dedup-skipping-work-thats-already-done)). When Sonarr or Radarr upgrades a file, the old file's BIF is removed. If the same file is also in Plex or Jellyfin, it is decoded once and each server gets its own output ([multi-server guide](multi-server.md)).

## Triggers for Emby

- Emby webhooks (needs Emby Premiere). Go to **Dashboard → Webhooks → Add Webhook**, point it at `https://<this-app>/api/webhooks/incoming?token=<webhook secret>` and tick **Library → New Media Added**.
- Sonarr and Radarr. No Premiere needed. See [Previews as soon as Sonarr or Radarr imports a file](sonarr-radarr-preview-thumbnails.md).
- A Recently added schedule (**Automation → Schedules**). No Premiere needed. It polls Emby for items added within a lookback window ([details](guides.md#option-b--recently-added-scanner-universal)).
- **Start new job** or **Process a file or folder** on the Dashboard, for a full library or one-off regeneration.

## What Emby does on its own

Emby's thumbnail extraction is a per-library setting and is not on its [Premiere feature list](https://emby.media/support/articles/Premiere-Feature-Matrix.html). It runs on the CPU. An Emby staff reply says: "We use ffmpeg to create the images, and our own code to write the bif files" ([forum](https://emby.media/community/topic/96831-i-just-want-to-generate-the-thumbnail-previews-bif/)). It runs as a scheduled task or during library scans. Users report it only reliably picks up newly detected files, not older items missing a BIF ([forum](https://emby.media/community/topic/136433-question-about-video-preview-thumbnail-extraction-scheduled-task/), user report). See the [comparison](comparison.md) for when Emby's built-in is the better pick.

> [!NOTE]
> A GPU doesn't always help. One Emby plugin developer argues most of the time goes on reading and seeking the file, so hardware decode gains little ([forum](https://emby.media/community/topic/49481-fr-use-hw-acceleration-for-chapter-image-extraction/)). On slow or busy disks that is true here too. A GPU helps when storage can keep up. On multi-disk shares, see the FAQ on [disk-bound setups](faq.md#why-is-generation-slow-on-my-unraid-or-mergerfs-array).

## Limits

- It runs only in Docker and is used through its web UI. There is no command line ([Getting started](getting-started.md#prerequisites)).
- Write access to the media folders is required for Emby output.
- Dolby Vision Profile 5 needs an NVIDIA or Intel GPU, or a hardware Vulkan driver in the container ([HDR and Dolby Vision](hdr-dolby-vision-thumbnails.md)).
- It doesn't make chapter thumbnails.
- Platform limits for GPUs are in [Getting started](getting-started.md#gpu-acceleration).
