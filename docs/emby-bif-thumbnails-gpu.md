---
title: Emby preview thumbnails (BIF) with GPU acceleration
heading: Emby preview thumbnails (BIF) with GPU acceleration
description: Emby's thumbnail extraction has no GPU option. Media Preview Generator makes Emby BIF files on a GPU and saves
  them next to each video.
---

Emby's own thumbnail extraction runs on the CPU. To make the BIF files on an NVIDIA, Intel or AMD GPU, run Media Preview Generator in Docker with your GPU passed through.

It saves `<video name>-320-10.bif` next to each video, the name Emby uses for previews saved in media folders. Then it tells Emby to pick the file up, so the container needs write access to your media.

![Emby's web player mid-scrub, showing a preview thumbnail this app made](images/player-emby.webp)

*Tears of Steel, (CC) Blender Foundation \| mango.blender.org, [CC BY 3.0](https://creativecommons.org/licenses/by/3.0/).*

## Setup

1. Run the container with your GPU passed through ([Getting started](getting-started.md#gpu-acceleration)).
2. Mount the media folder read-write, and set `PUID` and `PGID` to a user that can write there. A `:ro` mount fails with "Read-only file system" and the wrong user fails with "permission denied". Emby doesn't need the `/plex` mount.
3. Add a GPU worker group in **Settings → Workers**. A GPU in another machine can join as a [worker node](remote-nodes.md).
4. Add the Emby server in the setup wizard or under **Servers**. Enter the server URL, plus a username and password or an API key.
5. If Emby and the container see the media at different paths, add [path mappings](reference.md#path-mappings).
6. Open the server's **Setup Health** tab. It recommends turning Emby's chapter-image extraction off and real-time monitoring on, each with one click ([details](guides/previews-readiness.md#chapter-extraction)).

Test one video before a full library:

1. On the Dashboard, use **Process a file or folder** on one movie or episode.
2. Open the job and click **Open logs and files** to see the result.
3. Scrub the video in Emby.

If the GPU is in a separate machine, check the mounts in [Offload preview generation](multi-server.md#offload-preview-generation-to-another-machine) first.

## What happens to each file

1. Something starts a job: a webhook, a schedule, the Recently added scan or you.
2. FFmpeg decodes the file on a GPU worker, scales it and tone-maps HDR. If that GPU can't decode it, your other GPUs try, then the CPU.
3. The thumbnails are packed into `<video name>-320-<interval>.bif` next to the video. They are 320 pixels wide and the interval defaults to 10 seconds.
4. The app tells Emby the file changed.

Later jobs skip files whose BIF is current and redo files that were replaced ([smart dedup](multi-server.md#smart-dedup-skipping-work-thats-already-done)). When Sonarr or Radarr upgrades a file, the old file's BIF is removed.

A file that is also in Plex or Jellyfin is decoded once, and each server gets its own format ([multi-server guide](multi-server.md)).

## Triggers for Emby

| Trigger | Emby Premiere | How to set it up |
|---|---|---|
| Emby webhook | Needed | [Add the webhook in Emby](multi-server.md#emby-webhook) |
| Sonarr and Radarr | Not needed | [Previews on import](sonarr-radarr-preview-thumbnails.md) |
| Recently added schedule (**Automation → Schedules**) | Not needed | [Recently added scan](guides.md#option-b--recently-added-scanner-universal) |

For a full library or a single file, use **Start new job** or **Process a file or folder** on the Dashboard.

## What Emby does on its own

Emby's thumbnail extraction is set per library and runs on the CPU. It is not on the [Premiere feature list](https://emby.media/support/articles/Premiere-Feature-Matrix.html). An Emby staff reply says: "We use ffmpeg to create the images, and our own code to write the bif files" ([forum](https://emby.media/community/topic/96831-i-just-want-to-generate-the-thumbnail-previews-bif/)).

It runs as a scheduled task or during library scans. One user reports that it only reliably picks up newly found files, so older items can stay without a BIF ([forum](https://emby.media/community/topic/136433-question-about-video-preview-thumbnail-extraction-scheduled-task/)).

The [comparison](comparison.md) says when Emby's built-in is the better pick.

> [!NOTE]
> A GPU helps only when your storage can keep up. One Emby plugin developer argues that most of the time goes on reading and seeking the file ([forum](https://emby.media/community/topic/49481-fr-use-hw-acceleration-for-chapter-image-extraction/)). That is true here too on slow or busy disks. See [disk-bound setups](faq.md#why-is-generation-slow-on-my-unraid-or-mergerfs-array).

## Limits

- It runs only in Docker and you use it through its web page. There is no command line ([Getting started](getting-started.md#prerequisites)).
- Write access to the media folders is required for Emby output.
- Dolby Vision Profile 5 needs an NVIDIA or Intel GPU, another GPU with a hardware Vulkan driver, or a worker node on a Mac with Apple silicon ([HDR and Dolby Vision](hdr-dolby-vision-thumbnails.md)).
- It doesn't make chapter thumbnails.
- [GPU limits per platform](getting-started.md#gpu-acceleration).
