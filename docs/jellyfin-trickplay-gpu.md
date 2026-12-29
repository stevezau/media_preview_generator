---
title: "Jellyfin trickplay images: why they take so long and how to speed them up"
heading: "Jellyfin trickplay: why it is slow and how to speed it up"
description: What Jellyfin trickplay images are, the settings that make them faster, how to turn them off, and how to make
  them on a GPU outside Jellyfin.
---

Trickplay images are the small pictures Jellyfin shows while you drag a video's timeline. Jellyfin makes them with FFmpeg on one CPU thread and decodes the whole video by default, so a large library can take days.

Start with [Jellyfin's own settings](#start-with-jellyfins-own-settings): key-frame-only extraction speeds it up a lot. If a backlog is still too slow, or you also run Plex or Emby, Media Preview Generator can [make the same images](#how-media-preview-generator-writes-trickplay) on a GPU, on this machine or another one. That needs Jellyfin 10.10 or newer.

![Jellyfin's web player mid-scrub, showing a preview thumbnail this app made](images/player-jellyfin.webp)

*Tears of Steel, (CC) Blender Foundation \| mango.blender.org, [CC BY 3.0](https://creativecommons.org/licenses/by/3.0/).*

## Start with Jellyfin's own settings

Jellyfin makes trickplay images itself (10.9 and newer). Most of its speed options ship off. They are under **Dashboard → Playback → Trickplay**, and the defaults are in Jellyfin's [`TrickplayOptions.cs`](https://github.com/jellyfin/jellyfin/blob/master/MediaBrowser.Model/Configuration/TrickplayOptions.cs).

- Key-frame-only extraction (default off). Jellyfin's description: "Significantly faster, but is not compatible with all decoders and/or video files." Try it first.
- FFmpeg threads (default 1). Raise it if the server has spare cores.
- Process priority (default below normal). Below normal lets playback win when the CPU is busy.
- Hardware decoding (default off).
- Hardware MJPEG encoding (default off). Jellyfin's help text says it only works with QSV, VA-API, VideoToolbox and RKMPP ([source](https://github.com/jellyfin/jellyfin-web/blob/master/src/strings/en-us.json)).
- Interval and width (default 10 seconds, 320 px, 10×10 tiles). A longer interval means fewer frames to make.

Hardware decoding is not a guaranteed win. A Jellyfin core team member [has said](https://forum.jellyfin.org/t-solved-trickplay-slow-w-nvidia-gpu-nvdec) its use in 10.9 trickplay is "not the most efficient", and users report it failing on some files or not beating the CPU ([report](https://github.com/jellyfin/jellyfin/issues/13468)). Test on a few files before relying on it.

For HDR that looks grey or washed out, turn on tone mapping in Jellyfin's transcoding settings. Jellyfin only tone-maps trickplay when it is on ([HDR and Dolby Vision thumbnails](hdr-dolby-vision-thumbnails.md)).

## Where the images are, and how to turn trickplay off

Jellyfin keeps them in its own data folder, or next to each video when **Save trickplay images next to media** is on for the library.

To stop making them, open the library's settings (**Dashboard → Libraries**, then **Manage Library**) and clear **Enable trickplay image extraction**. Jellyfin then also deletes that library's trickplay images on its next refresh. Keep it on if this app makes that library's trickplay, because those images go too.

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

Jellyfin adopts these files and doesn't generate its own. With **Store trickplay off the media drive** on (**Servers → Edit** for the server), the same files go to `<Jellyfin config>/data/trickplay/<first two characters of the item id>/<item id>/320 - 10x10/` in Jellyfin's config folder instead. Details are in [Output formats per server](multi-server.md#per-vendor-output-formats).

What that needs:

- Jellyfin 10.10 or newer ([why](guides/previews-readiness.md#version)). Skip Intro and Skip Credits need 10.11 or 12.0 ([requirements](skip-intro-credits.md)).
- The media folder mounted read-write for the default layout. Match `PUID` and `PGID` to the media's owner. Off-media mode needs the Jellyfin config folder mounted read-write instead.
- In each library, **Enable trickplay image extraction** and **Save trickplay images next to media** on, and scan-time extraction set as described below.
- Tile geometry that matches Jellyfin's server trickplay options. **Apply recommended** on the Jellyfin server sets it ([details](guides/previews-readiness.md#trickplay-options)).

> [!WARNING]
> Don't turn off **Enable trickplay image extraction** on a library. Jellyfin then deletes the `.trickplay` folders on its next refresh, including ones this app wrote. The app asks you to type a confirmation before it changes that setting.

The [**Setup Health**](guides/previews-readiness.md) tab (**Servers → Edit**) checks these and can fix them.

## When you need the Media Preview Bridge plugin

The plugin tells Jellyfin about trickplay this app wrote ([plugin README](https://github.com/stevezau/media_preview_generator/blob/dev/plugins/jellyfin/README.md)).

Previews next to the media (the default): the plugin is optional.

- With the plugin, new trickplay appears as soon as it is written. Turn scan-time extraction off.
- Without it, keep **Extract trickplay images during the library scan** on. A library scan then picks up the previews of a new video. All other previews wait for Jellyfin's daily trickplay task (3 AM by default), so give that task a schedule.

Previews off the media drive: the plugin is required. Set **Jellyfin config folder** to where that folder is mounted read-write in this container, and turn **Save trickplay images next to media** off in Jellyfin. The media can stay read-only. See [off-media mode](guides/previews-readiness.md#jellyfin-config-folder).

Install it from the server's **Setup Health** tab. Or add this repository in Jellyfin → **Dashboard → Plugins → Repositories**, then install **Media Preview Bridge**:

```text
https://mediapreviewgenerator.dev/jellyfin-plugin/manifest.json
```

## Check one file first

After [installing the container](getting-started.md), fix the checks under **Servers → Edit → Setup Health**. Then use **Process a file or folder** on the Dashboard on one movie or episode, check the result in **Job details** (**Open logs and files** shows why a file is waiting or failed), and scrub the video in Jellyfin.

If the previews exist but the player doesn't show them, check the plugin, library scan timing and tile geometry before regenerating the library. For remote processing, follow the [shared-media and output-mount checklist](multi-server.md#offload-preview-generation-to-another-machine).

## Triggering from Jellyfin

Install Jellyfin's **Webhook** plugin. Add a Generic destination pointing at `https://<this-app>/api/webhooks/incoming?token=<webhook secret>`, and subscribe it to **Item Added**. The app recognises Jellyfin's payload and looks up the file path. A **Recently added** schedule also works with Jellyfin, and needs no plugin. See [Webhook setup per server](multi-server.md#webhook-configuration-per-vendor).

## Limits

- It runs only in Docker and is used through its web UI. There is no command line ([Getting started](getting-started.md#prerequisites)).
- New files are retried while Jellyfin indexes them ([retry queue](multi-server.md#slow-backoff-retry-queue)).
- It doesn't make chapter thumbnails.
- [GPU limits per platform](getting-started.md#gpu-acceleration).
