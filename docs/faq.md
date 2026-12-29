---
title: FAQ
heading: FAQ
description: 'Answers to common Media Preview Generator questions: Plex, Emby and Jellyfin support, Windows and Docker, GPU
  choice, speed, RAM use and skipped files.'
faq_schema: true
---

> [Back to Docs](README.md)

For errors, see [Troubleshooting](guides.md#troubleshooting). For HDR and Dolby Vision, see [HDR & Dolby Vision](guides.md#hdr--dolby-vision). Setup is in [Getting Started](getting-started.md), settings in the [Configuration & API Reference](reference.md).

## Contents

- [Common questions](#common-questions)
- [General](#general)
- [Intro & Credits](#intro--credits)
- [GPUs](#gpus)
- [Performance](#performance)
- [Docker](#docker)
- [Processing](#processing)

<!-- An <a id> at the end of a heading is the id the old MkDocs site gave that question, so links to it in issues and forums still land (tests/test_docs_site.py). No space before it: a space would change the heading's own id. Each q in docs/_data/faq.yml (full answers, shown on the home page) must equal a heading here. -->

## Common questions

### Why are my Plex preview thumbnails taking so long?

Plex makes them on the CPU during its scheduled maintenance window, and a large library can take days. A GPU with this app starts on each file as it arrives. [More: Plex previews on a GPU](plex-preview-thumbnails-gpu.md)

### Can I generate Plex preview thumbnails with a GPU?

Not with Plex itself. This app does it with FFmpeg on an NVIDIA, Intel or AMD GPU. It writes the result into Plex's config folder, which it needs read-write. [More: Plex previews with a GPU](plex-preview-thumbnails-gpu.md)

### How do I make Jellyfin trickplay generation faster?

Start with Jellyfin's own settings: hardware decoding, key-frame-only extraction and more FFmpeg threads. If it still falls behind, this app can make the previews on a GPU, including one in another machine. [More: Slow Jellyfin trickplay](jellyfin-trickplay-gpu.md)

### Does Emby's thumbnail extraction use the GPU?

No. This app makes Emby BIF files on a GPU and saves them next to each video, so the media folder must be writable. [More: Emby BIF previews with a GPU](emby-bif-thumbnails-gpu.md)

### Can previews be made as soon as Sonarr or Radarr imports a file?

Yes. Add a webhook in Sonarr or Radarr for import and upgrade.

The app waits for a quiet period (60 seconds by default), then makes the previews. It retries while the media server is still indexing the file. [More: Previews on Sonarr or Radarr import](sonarr-radarr-preview-thumbnails.md)

### Why are my HDR or Dolby Vision preview thumbnails washed out or green?

Frames grabbed without tone mapping carry HDR colours. This app tone-maps HDR10, HLG and HDR10+. Dolby Vision Profile 5 needs an NVIDIA, Intel or Apple silicon GPU, or another GPU with a hardware Vulkan driver in the container. [More: HDR and Dolby Vision previews](hdr-dolby-vision-thumbnails.md)

---

## General

### What does Media Preview Generator do?<a id="what-does-this-tool-do"></a>

It makes scrubbing previews for Plex, Emby and Jellyfin on your GPUs or CPU. A file on several servers is processed once and written to each in its own format ([Multiple servers](multi-server.md#per-vendor-output-formats)).

It can also add Skip Intro and Skip Credits buttons. See [Intro & Credits](#intro--credits).

### Which Plex, Emby and Jellyfin settings should I change?<a id="what-plexembyjellyfin-settings-should-i-use"></a>

Turn off each server's own preview generation. In Plex, set **Generate video preview thumbnails** to **Never**. For Emby and Jellyfin, see [Recommended media-server settings](getting-started.md#recommended-media-server-settings). [Setup Health](guides/previews-readiness.md) checks them and can change them.

### Does it run on Windows or Unraid?<a id="does-this-work-on-windows"></a>

Yes, in Docker.

| Where Docker runs | GPU use |
|-------------------|---------|
| Unraid (there is a Community Applications template) | NVIDIA, Intel or AMD |
| Windows (Docker Desktop with WSL2) | NVIDIA only. Intel and AMD run on the CPU. |
| macOS | None. The CPU does the work. |

A [worker node](remote-nodes.md) installed outside Docker on a Mac with Apple silicon uses its GPU.

If Plex itself is installed on Windows or on a Mac with Apple silicon, Intro & Credits also needs a [Plex database node](remote-nodes.md) beside it. See [Windows](getting-started.md#windows) and [Unraid](getting-started.md#unraid).

### Can it make Plex's Auto-Sync Subtitles work on every file?<a id="does-it-find-voice-activity"></a>

Yes, if you turn on voice activity. Auto-Sync Subtitles is a Plex Pass feature that needs each video analysed first.

This app analyses files on its CPU workers, including ones Plex fails on, and stores the result in Plex. See [Plex voice activity](plex-subtitle-auto-sync.md).

### Does it make chapter thumbnails too?<a id="does-this-generate-chapter-thumbnails"></a>

Yes, optionally, for Plex Media Server **1.43.4 or newer**. It is off by default and uses the CPU, not the GPU. A version split into several files is skipped. See [Plex chapter thumbnails](guides.md#plex-chapter-thumbnails).

### Do I need a GPU to use Media Preview Generator?<a id="can-i-use-this-without-a-gpu"></a>

No. Without one it runs on CPU workers. Set how many in **Settings → Workers**, and remove or turn off any GPU groups.

With GPUs, a file that one GPU can't decode goes to your other GPUs, then the CPU.

### Is there a Windows .exe, or do I need Docker?<a id="is-docker-required-is-there-a-standalone-exe"></a>

You need Docker. It runs on Linux, Windows (Docker Desktop with WSL2), macOS, Unraid and Synology. See [Getting Started](getting-started.md).

### Does my media server need to run in Docker too?

No. Plex, Emby and Jellyfin can run in Docker or not. This app needs:

- network access to each server (by default port 32400 for Plex, 8096 for Emby and Jellyfin)
- the mounts in [Volume mounts](getting-started.md#volume-mounts)

### Can it run on a different machine from Plex, Emby or Jellyfin?<a id="can-i-run-this-on-a-different-machine-than-my-media-servers"></a>

Yes, on any machine that can reach your servers over the network. It needs your media files, and for Plex also Plex's config folder (over NFS, SMB or a shared volume). See [Networking](getting-started.md#networking).

With Plex on another machine, run a [Plex database node](remote-nodes.md) beside Plex for Intro & Credits, chapter thumbnails, loudness analysis or voice activity.

To use a GPU in another machine, add it as a [worker node](remote-nodes.md).

### Does it work with Jellyfin and Emby, not just Plex?<a id="does-this-work-with-jellyfin-or-emby"></a>

Yes. Add each server on the **Servers** page. See [Multiple servers](multi-server.md) for setup, webhooks and per-server library and exclude rules.

---

## Intro & Credits

### Does it add Skip Intro and Skip Credits buttons?

Yes, on Plex, Emby and Jellyfin, once you turn it on for each server. What each server needs:

- **Plex**: Plex Pass on the server, and for viewers (or their Plex Home). The app runs on the same machine as Plex, or a Plex database node runs there for it.
- **Jellyfin** 10.11 or 12.0: the Media Preview Bridge plugin.
- **Emby** 4.9, 4.10 or 4.11: the Media Preview Bridge for Emby plugin. Skip Intro also needs Emby Premiere. Skip Credits doesn't.

[More: Skip Intro and Skip Credits](skip-intro-credits.md)

### How does it find intros and credits?

It uses these, once per file for all your servers:

- the file's chapters
- online skip databases
- the theme song a season's episodes share
- the credit roll

If they can't settle it, it writes nothing. You can add or adjust markers in the Inspector.

### Will it overwrite Plex's or Emby's own markers?

Yes with **Use this app's markers**, the default. Choose **Keep Plex's** or **Keep Emby's** in the server's Intro & Credits settings and it leaves them alone.

---

## GPUs

### How do I check which GPUs it found?<a id="how-do-i-know-which-gpus-are-detected"></a>

Open **Settings → Processing options → GPU device tuning**. It lists each detected GPU with its name and device. **Rescan GPUs** checks again. The Workers panel on the Dashboard shows which groups use them.

If it says the GPU check didn't finish, FFmpeg gave no answer. The app keeps the GPUs it found before, or uses the CPU if it hasn't found any.

It checks again after 1 minute, then 5, then every 15 minutes.

### Can it use more than one GPU?<a id="can-i-use-multiple-gpus"></a>

Yes. In **Settings → Workers**, add each GPU as a device in a worker group and set its worker count. Each group can run on its own hours.

GPUs in other machines can join as [worker nodes](remote-nodes.md).

### Which GPU is best for preview thumbnails?<a id="which-gpu-should-i-use"></a>

The one you already have. With none, the CPU does the work, more slowly. See [Supported GPUs](getting-started.md#supported-gpus).

### Does it handle HDR and Dolby Vision?<a id="hdr--dolby-vision-support"></a>

Yes. It tone-maps HDR10, HLG and HDR10+, and uses the HDR10 layer of Dolby Vision Profile 7 and 8. Profile 5 needs an NVIDIA, Intel or Apple silicon GPU, or another GPU with a hardware Vulkan driver. Without one, its thumbnails have a green and purple tint. See [HDR and Dolby Vision](hdr-dolby-vision-thumbnails.md).

---

## Performance

### How many workers and threads should I set?<a id="how-many-threads-should-i-use"></a>

Set each device's worker count in **Settings → Workers** (1 to 64). Start low and raise it while you watch system load. See [Worker configuration](getting-started.md#worker-configuration).

### Why is CPU usage high when I have a GPU configured?

GPU workers still use the CPU to pick frames and save the JPEG images, more on HDR and Dolby Vision.

If several GPU workers compete for the CPU, lower **FFmpeg threads per worker** (**Settings → Processing options → GPU device tuning**, one value per GPU). The default is 2, and 0 means no cap.

### How much RAM does each worker use?

Typical use per worker with hardware decoding:

| Content | Per worker |
|---|---|
| SDR 1080p | About 90 to 200 MB |
| 4K HDR10 or Dolby Vision Profile 7 and 8 | About 250 to 300 MB |
| 4K Dolby Vision Profile 5 | About 350 to 500 MB |

Reading on-screen credit text adds about 200 MB per worker.

On a GPU worker it also takes up to 1 GB of GPU memory (system RAM on an integrated GPU). If the GPU doesn't have room for all its workers, some of them take turns.

### What does thumbnail quality 1-10 change?<a id="whats-thumbnail-quality-1-10"></a>

Lower numbers give higher quality and larger files.

- Quality 2 is the highest quality. 1 gives the same result as 2.
- Quality 4 is the default.
- Quality 10 is the lowest quality.

### Why is generation slow on my Unraid or mergerfs array?<a id="generation-feels-disk-bound-on-my-multi-disk-setup-unraidmergerfsjbod--how-do-i-speed-it-up"></a>

On a share made of several disks, going through files in order can keep every worker on one disk.

1. Open **Start new job**, or edit a full-library schedule.
2. Set **Processing order** to **Random**.

Workers then read from different disks at the same time.

---

## Docker

### Why does my container fail to start?

The usual cause is `init: true` in your Docker Compose file, or `--init` on `docker run`. Check the log:

```bash
docker logs media-preview-generator
```

The line `s6-overlay-suexec: fatal: can only run as pid 1` means one of them is set. Remove it. Otherwise read the last lines of the log.

### Why can't the container find my files?

Either the media isn't mounted into this container, or your server and this container see it at different paths. The setup wizard's **Files** step tells you which.

After setup, compare the path in the job log with the container's [volume mounts](getting-started.md#volume-mounts). If they differ, add a [path mapping](reference.md#path-mappings).

### Where do I find the access token?<a id="how-do-i-get-the-authentication-token"></a>

See [Access token](getting-started.md#authentication-token).

---

## Processing

### Can I make previews for some libraries only?<a id="can-i-process-specific-libraries-only"></a>

Yes. On the **Servers** page, click **Edit** on a server and use its **Libraries** tab to choose which libraries get previews.

### Can I make previews for videos in a Plex Photo library?

Yes. Switch on **Previews** for it on the server's **Libraries** tab (**Servers → Edit**). Photo libraries start off.

The videos get previews and the photos are skipped. Chapter thumbnails, Intro & Credits, loudness analysis and voice activity don't run on Photo libraries.

Phone videos are often short: at the default 10 seconds, a 15-second video gets one or two thumbnails. A lower **Thumbnail interval** (**Settings → Processing options**) gives more, and it applies to every library.

If Library Health shows **No files** for a Photo library that has videos, update your [Plex database node](remote-nodes.md).

### Why does an Emby or Jellyfin home video library find nothing?<a id="emby-jellyfin-home-videos"></a>

Home video, music video and photo libraries on Emby and Jellyfin aren't supported yet. Only movies and episodes are scanned.

### How do I redo previews that already exist?<a id="how-do-i-regenerate-existing-thumbnails"></a>

When you start a job, choose **Regenerate all** instead of **Missing only**.

### After an upgrade, will files be redone?<a id="after-an-upgrade-will-files-be-redone"></a>

No. An upgrade never redoes a finished file on its own. When an upgrade improves a feature's results, the bell shows **This update improves results** with two buttons:

- **Redo them** redoes only the older results (for Intro & Credits, only those the upgrade can change).
- **Keep** leaves them, until a later upgrade improves results again.

The Settings page also has a line with a **Redo** button for each feature:

| Settings section | Redoes |
|------------------|--------|
| **Thumbnails** | Previews and chapter thumbnails |
| **Intro & Credits** | Markers |
| **Job execution** | Loudness analysis and voice activity |

A line shows while the feature is on and has older results. It goes once a redo of every library finishes without errors, so a redo of one library from [Library Health](guides.md#library-health) leaves it there.

**Regenerate preview** and **Re-detect Intro & Credits** in the Inspector always use the newest version. Locked markers, Plex's own chapter images and Plex's own loudness analysis are never redone.

### Why does it skip some files?<a id="why-is-it-skipping-some-files"></a>

- The previews already exist. Choose **Regenerate all** when starting a job to redo them.
- The file wasn't found. Check your [path mappings](reference.md#path-mappings).
- The file is gone from disk. A newer file replaced it before its job ran, and the newer file is processed on its own.
- FFmpeg can't read the file. The job log says why.

### Why does a worker's ETA show "-"?<a id="why-does-eta-show-calculating-for-so-long"></a>

The ETA stays "-" until FFmpeg reports its progress. Before that, the card shows the step the worker is on, such as finding the file on a server.

### What is the webhook / Sonarr / Radarr path column for?

It matters only for [webhooks](guides.md#webhook-integration). Sonarr, Radarr and Tdarr send the path as their own container sees it.

The **Path on Apps (Sonarr, Radarr, Webhooks)** column in a path mapping row translates it. For example:

| Container | Sees the file as |
|-----------|----------------------|
| Plex, Emby or Jellyfin | `/data/tv/Show/episode.mkv` |
| Sonarr | `/tv/Show/episode.mkv` |
| This app | `/mnt/media/tv/Show/episode.mkv` |

If you don't use webhooks, or every container uses the same media paths, leave that column blank.

---

[Back to Docs](README.md) | [Main README](https://github.com/stevezau/media_preview_generator/blob/dev/README.md)
