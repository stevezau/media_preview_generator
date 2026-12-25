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

Not with Plex itself. This app does it with FFmpeg on an NVIDIA, Intel or AMD GPU and writes the result into Plex's config folder, which it needs read-write. [More: Plex previews with a GPU](plex-preview-thumbnails-gpu.md)

### How do I make Jellyfin trickplay generation faster?

Start with Jellyfin's own settings: hardware decoding, key-frame-only extraction and more FFmpeg threads. If it still falls behind, this app can make the previews on a GPU, including one in another machine. [More: Faster Jellyfin trickplay](jellyfin-trickplay-gpu.md)

### Does Emby's thumbnail extraction use the GPU?

No. This app makes Emby BIF files on a GPU and saves them next to each video, so the media folder must be writable. [More: Emby BIF previews with a GPU](emby-bif-thumbnails-gpu.md)

### Can previews be made as soon as Sonarr or Radarr imports a file?

Yes. Add a webhook in Sonarr or Radarr for import and upgrade. The app waits for a quiet period (60 seconds by default), makes the previews, and retries while the media server is still indexing the file. [More: Previews on Sonarr or Radarr import](sonarr-radarr-preview-thumbnails.md)

### Why are my HDR or Dolby Vision preview thumbnails washed out or green?

Frames grabbed without tone mapping carry HDR colours into an ordinary picture. This app tone-maps HDR10, HLG and HDR10+. Dolby Vision Profile 5 needs an NVIDIA or Intel GPU, or another GPU with a hardware Vulkan driver in the container. [More: HDR and Dolby Vision previews](hdr-dolby-vision-thumbnails.md)

---

## General

### What does Media Preview Generator do?<a id="what-does-this-tool-do"></a>

It makes the scrubbing previews for Plex, Emby and Jellyfin, alone or together, on a machine you choose, using every GPU it finds. A file on several servers is processed once and written to each server in its own format (see [Multiple servers](multi-server.md#per-vendor-output-formats)). It can also add Skip Intro and Skip Credits buttons: see [Intro & Credits](#intro--credits).

### Which Plex, Emby and Jellyfin settings should I change?<a id="what-plexembyjellyfin-settings-should-i-use"></a>

Turn off each server's own preview generation. In Plex, set **Generate video preview thumbnails** to **Never**. For Emby and Jellyfin, the settings per library are in [Recommended media-server settings](getting-started.md#recommended-media-server-settings). The **Setup Health** tab of **Servers → Edit** checks them and can change them for you. See [Setup Health](guides/previews-readiness.md).

### Does it run on Windows or Unraid?<a id="does-this-work-on-windows"></a>

Yes, in Docker. There is an Unraid Community Applications template. On Windows (Docker Desktop with WSL2) only NVIDIA GPUs are used. Intel and AMD GPUs there run on the CPU, and so does Docker on macOS. A [worker node](remote-nodes.md) installed natively on a Mac with Apple silicon uses its GPU. A Plex installed on Windows or on a Mac with Apple silicon needs a [Plex database node](remote-nodes.md) beside it for Intro & Credits. See [Windows](getting-started.md#windows) and [Unraid](getting-started.md#unraid).

### Can it make Plex's Auto-Sync Subtitles work on every file?<a id="does-it-find-voice-activity"></a>

Yes, for Plex, if you turn on voice activity. Auto-Sync Subtitles is a Plex Pass feature that needs each video analysed first, and Plex's own analysis can fail on some files for good. This app analyses those files on its CPU workers and stores the result in Plex. See [Plex voice activity](plex-subtitle-auto-sync.md).

### Does it make chapter thumbnails too?<a id="does-this-generate-chapter-thumbnails"></a>

Yes, optionally, for Plex Media Server **1.43.4 or newer**. It is off by default and uses the CPU, not the GPU. A version split into several files is skipped. See [Plex chapter thumbnails](guides.md#plex-chapter-thumbnails).

### Do I need a GPU to use Media Preview Generator?<a id="can-i-use-this-without-a-gpu"></a>

No. Without one it runs on CPU workers; set how many in **Settings → Workers**. Remove the GPU devices from your worker groups, or turn off the groups that use them. With a GPU, decoding moves off the CPU. A file one GPU can't decode goes to your other GPUs first, then the CPU.

### Is there a Windows .exe, or do I need Docker?<a id="is-docker-required-is-there-a-standalone-exe"></a>

Docker is required. There is no standalone executable. It runs anywhere Docker runs: Linux, Windows (Docker Desktop, WSL2 backend), macOS, Unraid and Synology. See [Getting Started](getting-started.md).

### Does my media server need to run in Docker too?

No. Plex, Emby and Jellyfin can run in Docker or not. This app needs network access to each server's API (port 32400 for Plex, 8096 for Emby and Jellyfin by default), and the mounts in [Volume mounts](getting-started.md#volume-mounts).

### Can it run on a different machine from Plex, Emby or Jellyfin?<a id="can-i-run-this-on-a-different-machine-than-my-media-servers"></a>

Yes. It can run anywhere that reaches your servers' APIs. For Plex it also needs Plex's config folder (over NFS, SMB or a shared volume). For Emby and Jellyfin it needs the media files. See [Networking](getting-started.md#networking). For Intro & Credits, chapter thumbnails, loudness or voice activity with Plex on another machine, run a [Plex database node](remote-nodes.md) beside Plex. To use a GPU in another machine, add it as a [worker node](remote-nodes.md).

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

From the file's chapters, online skip databases, the theme song a season's episodes share, or the credit roll itself. It does this once per file and sends the result to every server that has the file. If the sources can't settle an intro or credits, it writes nothing. You can still add or adjust one in the Inspector.

### Will it overwrite Plex's or Emby's own markers?

Only with **Use this app's markers**, which is the default. Choose **Keep Plex's** or **Keep Emby's** in the server's Intro & Credits settings and it leaves them alone.

---

## GPUs

### How do I check which GPUs it found?<a id="how-do-i-know-which-gpus-are-detected"></a>

Open **Settings → Processing options → GPU device tuning**. It lists each detected GPU with its name and device. **Rescan GPUs** checks again. The Workers panel on the Dashboard shows which groups use them.

If it says the GPU check didn't finish, FFmpeg gave no answer. The app keeps the GPUs it found before, or uses the CPU if it hasn't found any, and checks again after 1 minute, then 5, then every 15 minutes.

### Can it use more than one GPU?<a id="can-i-use-multiple-gpus"></a>

Yes. In **Settings → Workers**, add each GPU as a device in a worker group and set its worker count. GPUs in other machines can join as [worker nodes](remote-nodes.md). Each group can run on its own hours.

### Which GPU is best for preview thumbnails?<a id="which-gpu-should-i-use"></a>

The one you already have. Any GPU the container can reach decodes the video. With none, the CPU does it, more slowly. See [Supported GPUs](getting-started.md#supported-gpus).

### Does it handle HDR and Dolby Vision?<a id="hdr--dolby-vision-support"></a>

Yes. It tone-maps HDR10, HLG and HDR10+, and uses the HDR10 layer of Dolby Vision Profile 7 and 8. Profile 5 needs an NVIDIA or Intel GPU, or another GPU with a hardware Vulkan driver. Without one, its thumbnails have a green and purple tint. See [HDR and Dolby Vision](hdr-dolby-vision-thumbnails.md).

---

## Performance

### How many workers and threads should I set?<a id="how-many-threads-should-i-use"></a>

Set each device's worker count in **Settings → Workers** (1 to 64). Start low and raise it while watching system load. See [Worker configuration](getting-started.md#worker-configuration).

### Why is CPU usage high when I have a GPU configured?

GPU workers still use the CPU for frame selection and JPEG encoding. HDR content, especially Dolby Vision, uses more because frames move between CPU and GPU memory for colour conversion. If several GPU workers compete for the CPU, lower **FFmpeg threads per worker** (**Settings → Processing options → GPU device tuning**, one value per GPU). The default is 2, and 0 means no cap.

### How much RAM does each worker use?

Typical use per worker with hardware decoding:

| Content | Per worker |
|---|---|
| SDR 1080p | About 90 to 200 MB |
| 4K HDR10 or Dolby Vision Profile 7 and 8 | About 250 to 300 MB |
| 4K Dolby Vision Profile 5 | About 350 to 500 MB |

### What does thumbnail quality 1-10 change?<a id="whats-thumbnail-quality-1-10"></a>

Lower numbers give higher quality and larger files.

- Quality 2 is the highest quality. 1 gives the same result as 2.
- Quality 4 is the default.
- Quality 10 is the lowest quality.

### Why is generation slow on my Unraid or mergerfs array?<a id="generation-feels-disk-bound-on-my-multi-disk-setup-unraidmergerfsjbod--how-do-i-speed-it-up"></a>

When one share is backed by several disks (Unraid's `shfs`, mergerfs, JBOD), workers that process files in alphabetical order pile onto one disk at a time. Open **Start new job** (or edit a full-library schedule) and set **Processing order** to **Random**. Workers then read from different disks in parallel. Webhook jobs and Recently added scans don't have this setting, because they handle only a few files.

---

## Docker

### Why does my container fail to start?

The usual cause is `init: true` in your Docker Compose file, or `--init` on `docker run`. Run `docker logs media-preview-generator`: the line `s6-overlay-suexec: fatal: can only run as pid 1` means one of them is set. Remove it. Otherwise read the last lines of the log.

### Why can't the container find my files?

If the job log says a file wasn't found, the server and this container see the media at different paths. Add a path mapping: see [Path mappings](reference.md#path-mappings).

### Where do I find the access token?<a id="how-do-i-get-the-authentication-token"></a>

See [Access token](getting-started.md#authentication-token).

---

## Processing

### Can I make previews for some libraries only?<a id="can-i-process-specific-libraries-only"></a>

Yes. On the **Servers** page, click **Edit** on a server and use its **Libraries** tab to choose which libraries get previews.

### Can I make previews for videos in a Plex Photo library?

Yes. Switch on **Previews** for it on the server's **Libraries** tab (**Servers → Edit**). Photo libraries start off.
The videos get previews and the photos are skipped. Chapter thumbnails, Intro & Credits, loudness analysis and voice
activity don't run on Photo libraries.

Phone videos are often short: at the default 10 seconds, a 15-second video gets one or two thumbnails. A lower
**Thumbnail interval** (**Settings → Processing options**) gives more, and it applies to every library.

If Library Health shows **No files** for a Photo library that has videos, update your
[Plex database node](remote-nodes.md).

### Why does an Emby or Jellyfin home video library find nothing?<a id="emby-jellyfin-home-videos"></a>

Home video, music video and photo libraries on Emby and Jellyfin aren't supported yet. A scan lists movies and
episodes only. The job log and the library pickers say so next to the library.

### How do I redo previews that already exist?<a id="how-do-i-regenerate-existing-thumbnails"></a>

When you start a job, choose **Regenerate all** instead of **Missing only**.

### After an upgrade, will files be redone?<a id="after-an-upgrade-will-files-be-redone"></a>

No. An upgrade never redoes a finished file on its own. When an upgrade improves a feature's results, the bell shows **This update improves results** with **Redo them** and **Keep**. **Redo them** starts a job for only the older results. **Keep** leaves them as they are, and the choice is final until a later upgrade improves results again.

The same offer stays on the Settings page: a line with a **Redo** button under **Thumbnails** (previews and chapter thumbnails), in the **Intro & Credits** section and under **Job execution** (loudness analysis and voice activity). A line appears only while older results exist and the feature is on.

**Regenerate preview** and **Re-detect Intro & Credits** in the Inspector always use the newest version. Locked markers, Plex's own chapter images and Plex's own loudness analysis are never redone.

### Why does it skip some files?<a id="why-is-it-skipping-some-files"></a>

- The previews already exist. Choose **Regenerate all** when starting a job to redo them.
- The file wasn't found. Check your [path mappings](reference.md#path-mappings).
- The file is gone from disk. A newer file replaced it before its job ran, and the newer file is processed on its own.
- FFmpeg can't read the file. The job log says why.

### Why does a worker's ETA show "-"?<a id="why-does-eta-show-calculating-for-so-long"></a>

The ETA stays "-" until FFmpeg reports its progress. Before that, for example while the worker is finding the file on a server or reusing frames it already made, the card shows that step instead.

### What is the webhook / Sonarr / Radarr path column for?

It matters only if you use [webhooks](guides.md#webhook-integration). When Sonarr, Radarr or Tdarr send a webhook, the file path is the one inside their own container, which may differ from the path your media server and this app use. The webhook column in each server's path mapping row translates between them. For example:

| Container | Sees the file as |
|-----------|----------------------|
| Plex, Emby or Jellyfin | `/data/tv/Show/episode.mkv` |
| Sonarr | `/tv/Show/episode.mkv` |
| This app | `/mnt/media/tv/Show/episode.mkv` |

If you don't use webhooks, or every container uses the same media paths, leave the webhook column blank.

---

[Back to Docs](README.md) | [Main README](https://github.com/stevezau/media_preview_generator/blob/dev/README.md)
