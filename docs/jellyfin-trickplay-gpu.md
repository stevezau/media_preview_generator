---
title: "Jellyfin trickplay images: why they take so long and how to speed them up"
heading: "Jellyfin trickplay: why it is slow and how to speed it up"
description: What Jellyfin trickplay images are, the settings that make them faster, how to turn them off, and how to make
  them on a GPU outside Jellyfin.
---

Trickplay images are the small pictures Jellyfin shows while you drag a video's timeline. By default Jellyfin makes them on one CPU thread and decodes the whole video, so a large library can take days.

Start with [Jellyfin's own settings](#start-with-jellyfins-own-settings). Key-frame-only extraction speeds it up a lot.

If that is still too slow, or you also run Plex or Emby, Media Preview Generator can [make the same images](#how-media-preview-generator-writes-trickplay) on a GPU. It needs Jellyfin 10.10 or newer.

![Jellyfin's web player mid-scrub, showing a preview thumbnail this app made](images/player-jellyfin.webp)

*Tears of Steel, (CC) Blender Foundation \| mango.blender.org, [CC BY 3.0](https://creativecommons.org/licenses/by/3.0/).*

## Start with Jellyfin's own settings

Jellyfin 10.9 and newer makes trickplay images itself. The settings are under **Dashboard → Playback → Trickplay**, and the defaults are in Jellyfin's [`TrickplayOptions.cs`](https://github.com/jellyfin/jellyfin/blob/master/MediaBrowser.Model/Configuration/TrickplayOptions.cs).

| Setting | Default | What to do |
|---|---|---|
| Key-frame-only extraction | Off | Try this first. |
| FFmpeg threads | 1 | Raise it if the server has spare cores. |
| Process priority | Below normal | Keep it, so playback wins when the CPU is busy. |
| Hardware decoding | Off | Test on a few files. |
| Hardware MJPEG encoding | Off | Only for some GPUs. |
| Interval | 10 seconds | A longer interval means fewer frames to make. |

The default width is 320 px, with 10×10 tiles. Jellyfin says key-frame-only extraction is "Significantly faster, but is not compatible with all decoders and/or video files."

Its help text says hardware MJPEG encoding only works with QSV, VA-API, VideoToolbox and RKMPP ([source](https://github.com/jellyfin/jellyfin-web/blob/master/src/strings/en-us.json)).

Hardware decoding doesn't always help. A Jellyfin core team member [has said](https://forum.jellyfin.org/t-solved-trickplay-slow-w-nvidia-gpu-nvdec) its use in 10.9 trickplay is "not the most efficient". Users report it failing on some files or not beating the CPU ([report](https://github.com/jellyfin/jellyfin/issues/13468)).

If HDR thumbnails look grey or washed out, turn on tone mapping in Jellyfin's transcoding settings. Jellyfin only tone-maps trickplay when it is on ([HDR and Dolby Vision thumbnails](hdr-dolby-vision-thumbnails.md)).

## Where the images are, and how to turn trickplay off

Jellyfin keeps them in its own data folder. With **Save trickplay images next to media** on for a library, they are next to each video.

To stop making them:

1. Go to **Dashboard → Libraries** and click **Manage Library**.
2. Clear **Enable trickplay image extraction** in the library's settings.

> [!WARNING]
> Jellyfin then deletes that library's trickplay images on its next refresh, including ones this app made. Keep the setting on if this app makes that library's trickplay.

## When to move it off Jellyfin

- A large backlog still takes days after tuning.
- You want the decoding on another machine ([worker nodes](remote-nodes.md)) or a different GPU.
- You want trickplay made per file as soon as Sonarr or Radarr imports it ([how](sonarr-radarr-preview-thumbnails.md)).
- You also run Plex or Emby on the same files. Each file is decoded once and each server gets its own format.

Otherwise the built-in is simpler. See the [comparison](comparison.md).

## How Media Preview Generator writes trickplay

By default it writes Jellyfin's "saved with media" layout, next to each video:

```text
Movie (2010).trickplay/
    320 - 10x10/
        0.jpg   # sheet of 10×10 thumbnails
        1.jpg
```

Jellyfin uses these files and doesn't make its own.

You can keep them off the media drive instead: turn on **Store trickplay off the media drive** under **Servers → Edit** for the server. The files then go into Jellyfin's config folder:

```text
data/trickplay/<first two characters of the item id>/<item id>/320 - 10x10/
```

Details are in [Output formats per server](multi-server.md#per-vendor-output-formats).

What it needs:

- Jellyfin 10.10 or newer ([why](guides/previews-readiness.md#version)). Skip Intro and Skip Credits need 10.11 or 12.0 ([requirements](skip-intro-credits.md)).
- For files next to the media: **Save trickplay images next to media** on in each library, and the media folder mounted read-write, with `PUID` and `PGID` matching the media's owner.
- For files off the media drive: the Jellyfin config folder mounted read-write.
- **Enable trickplay image extraction** on in each library. With it off, Jellyfin [deletes the images](#where-the-images-are-and-how-to-turn-trickplay-off). Set scan-time extraction as described [below](#when-you-need-the-media-preview-bridge-plugin).
- Tile settings that match Jellyfin's server trickplay options. **Apply recommended** on the Jellyfin server sets them ([details](guides/previews-readiness.md#trickplay-options)).

The [**Setup Health**](guides/previews-readiness.md) tab (**Servers → Edit**) checks these and can fix them.

## When you need the Media Preview Bridge plugin

The plugin tells Jellyfin about trickplay this app wrote ([plugin README](https://github.com/stevezau/media_preview_generator/blob/dev/plugins/jellyfin/README.md)).

| Where the images are | Plugin |
|---|---|
| Next to the media (the default) | Optional |
| Off the media drive | Required |

### Trickplay next to the media with the plugin

New trickplay appears as soon as it is written. Turn **Extract trickplay images during the library scan** off.

### Trickplay next to the media without the plugin

Keep **Extract trickplay images during the library scan** on. A library scan then picks up the previews of a new video.

All other previews wait for Jellyfin's daily trickplay task (3 AM by default), so give that task a schedule.

### Trickplay off the media drive

1. Mount Jellyfin's config folder read-write in this container.
2. Set **Jellyfin config folder** to that mount.
3. In Jellyfin, turn **Save trickplay images next to media** off.

Your media can then stay read-only. See [off-media mode](guides/previews-readiness.md#jellyfin-config-folder).

### Install the plugin

Install it from the server's **Setup Health** tab. Or add this repository in Jellyfin under **Dashboard → Plugins → Repositories**, then install **Media Preview Bridge**:

```text
https://mediapreviewgenerator.dev/jellyfin-plugin/manifest.json
```

## Check one file first

1. [Install the container](getting-started.md).
2. Fix the checks under **Servers → Edit → Setup Health**.
3. On the Dashboard, use **Process a file or folder** on one movie or episode.
4. Open the job and click **Open logs and files** to see why a file is waiting or failed.
5. Scrub the video in Jellyfin.

If the previews exist but the player doesn't show them, check the plugin, library scan timing and tile settings before you remake the library. For a separate GPU machine, follow the [shared-media and output-mount checklist](multi-server.md#offload-preview-generation-to-another-machine).

## Triggering from Jellyfin

1. Install Jellyfin's **Webhook** plugin.
2. Add a **Generic** destination with this URL:

   ```text
   https://<this-app>/api/webhooks/incoming?token=<webhook secret>
   ```

3. Tick **Item Added**, **Movies**, **Episodes** and **Send All Properties (ignores template)**.

The app reads Jellyfin's message and looks up the file path. A **Recently added** schedule also works with Jellyfin and needs no plugin. See [Webhook setup per server](multi-server.md#webhook-configuration-per-vendor).

## Limits

- It runs only in Docker and you use it through its web page. There is no command line ([Getting started](getting-started.md#prerequisites)).
- New files are retried while Jellyfin indexes them ([retry queue](multi-server.md#slow-backoff-retry-queue)).
- It doesn't make chapter thumbnails.
- [GPU limits per platform](getting-started.md#gpu-acceleration).
