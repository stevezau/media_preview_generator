<div align="center">
  <img src="docs/images/icon.svg" alt="" width="96" height="96">

  <h1 align="center">Media Preview Generator</h1>

  <h3 align="center">Take the slowest jobs off your media server</h3>

  <p align="center">
    Making previews, finding intros and analysing audio can keep Plex, Emby or Jellyfin busy for days on a big library.
    <br />
    This app does that work on your spare GPUs and CPUs, on the same machine or another one.
  </p>

[![Release][release-shield]][release-url]
[![Docker Pulls][docker-shield]][docker-url]
[![Stargazers][stars-shield]][stars-url]
[![MIT License][license-shield]][license-url]
[![AI-Assisted][ai-shield]][ai-url]

  <p align="center">
    <a href="#quick-start">Quick start</a>
    &middot;
    <a href="https://mediapreviewgenerator.dev/">Docs</a>
    &middot;
    <a href="https://mediapreviewgenerator.dev/comparison/">How it compares</a>
    &middot;
    <a href="https://github.com/stevezau/media_preview_generator/discussions">Ask a question</a>
    &middot;
    <a href="https://github.com/stevezau/media_preview_generator/issues/new?labels=bug">Report a bug</a>
  </p>
</div>

[![A new episode is processed on a gaming PC, then Plex, Jellyfin and Emby get its previews, intro and credits. Then the players: preview thumbnails while scrubbing in Plex, and Skip Intro and Skip Credits in Jellyfin](docs/images/video-clip.webp)](https://mediapreviewgenerator.dev/#how-it-works)

[Watch the whole video](https://mediapreviewgenerator.dev/#how-it-works) (68 seconds).

<sub>Caminandes: Gran Dillama, (CC) Blender Foundation | caminandes.com,
[CC BY 3.0](https://creativecommons.org/licenses/by/3.0/).</sub>

## What it takes over

| Job | Runs on | Plex | Emby | Jellyfin |
| --- | --- | :---: | :---: | :---: |
| [Preview thumbnails](docs/how-to.md) (BIF files, trickplay) | GPU or CPU | Yes | Yes | Yes |
| [Skip Intro and Skip Credits](docs/skip-intro-credits.md) | GPU or CPU | Yes | Yes | Yes |
| [Loudness analysis](docs/plex-loudness-normalization.md), for even volume | CPU | Yes | No | No |
| [Voice activity](docs/plex-subtitle-auto-sync.md), for subtitle sync | CPU | Yes | No | No |
| [Chapter thumbnails](docs/guides.md#plex-chapter-thumbnails) | CPU | Yes | No | No |

Your media server keeps streaming and gets the finished results. The work can run on:

- the media server's own GPU: NVIDIA, Intel or AMD on Linux, NVIDIA on Windows
- a GPU or CPU in another machine, added as a [worker node](docs/remote-nodes.md) by pasting one command there
- a Mac with Apple silicon, as a worker node

## You decide how it's done

- Set how often a thumbnail is made (every 1 to 60 seconds), how sharp it is, and how HDR is converted.
- Pick which sources to trust for intros and credits. The Inspector shows every marker on the video, and you can move,
  add or lock one by hand.
- Pick which GPU or CPU does which job, how many files at once, and at what hours.

## Quick start

You need:

- Docker.
- Plex, Emby or Jellyfin (10.10 or newer), reachable from the container.
- Write access where previews go: Plex's config folder, or the media folder for Emby and Jellyfin.
- Optionally a GPU: its driver on the host, plus the NVIDIA Container Toolkit for NVIDIA on Linux.

```bash
docker run -d \
  --name media-preview-generator \
  --restart unless-stopped \
  -p 8080:8080 \
  --device /dev/dri:/dev/dri \
  -e PUID=1000 -e PGID=1000 \
  -v /path/to/media:/media \
  -v /path/to/plex/config:/plex \
  -v /path/to/app/config:/config \
  stevezzau/media_preview_generator:latest
```

Change three paths to yours: your media folder, Plex's config folder and a folder for this app's own settings. Without
Plex, leave out the `/plex` line.

Then match the GPU line to your machine:

| Your machine | The `--device /dev/dri:/dev/dri` line |
| --- | --- |
| Intel or AMD GPU on Linux | Keep it. |
| NVIDIA GPU | Replace it with `--gpus all -e NVIDIA_VISIBLE_DEVICES=all -e NVIDIA_DRIVER_CAPABILITIES=all`. |
| No GPU, Docker on a Mac, or Windows without NVIDIA | Delete it. |

Plex previews are saved in `/plex`, so with Plex alone you can mount the media read-only (`:ro`). Emby previews,
and Jellyfin's by default, are saved next to each video, so for those the media folder must be writable.

When the container runs, open `http://YOUR_IP:8080`, choose an access token and follow the setup wizard. It checks that the
app can open your files, finds your GPU and lets you make a first preview.

The Docker Hub account is `stevezzau`, with two z's. If you still use the old `plex_generate_vid_previews` image, switch to
this one: the old one gets no updates.

Docker Compose, Unraid and GPU details: [Getting started](docs/getting-started.md).

## What it looks like

| Dashboard |
| --- |
| ![The Dashboard: three connected servers, GPU and CPU workers making previews with speed and ETA, and the job queue](docs/images/dashboard.webp) |

| Intro & Credits: every marker, and where it came from |
| --- |
| ![The Inspector on one episode: its thumbnails along a timeline, the intro and credits marked on it for this app, Plex and Jellyfin, and what each detection source found](docs/images/markers.webp) |

| A finished job: one file, previews on all three servers |
| --- |
| ![A completed job's details with the Files tab open: one file marked Generated, with Home Plex, Home Jellyfin and Home Emby listed as its servers](docs/images/tour-publish.webp) |

## Features

### Starts when a file arrives

Sonarr, Radarr, Tdarr and your media server can tell the app about new files, so a new episode doesn't wait for the server's
nightly maintenance. Schedules and the Recently added scan catch the rest. See
[webhooks and schedules](docs/guides.md).

### One file, every server

When several servers hold a file, it is decoded once and each server gets its own format. Files with current previews
are skipped, and a replaced file, such as a Radarr upgrade, is redone.

### HDR, Dolby Vision and files a GPU can't read

HDR and Dolby Vision are tone-mapped, so previews don't come out grey or green (see
[HDR](docs/hdr-dolby-vision-thumbnails.md)). If one GPU can't read a file, your
other GPUs try, then the CPU. On Plex, videos in a
[Photo library](docs/faq.md#can-i-make-previews-for-videos-in-a-plex-photo-library) get previews too, once you switch that library on.

### Intros and credits from several sources

The app looks at the file's chapters, online skip databases, the season's theme song and the
credits text on screen. When it isn't sure, it sends nothing. Plex needs Plex Pass, Emby needs Premiere for Skip Intro,
and Jellyfin and Emby need this app's plugin. See [what each server needs](docs/skip-intro-credits.md).

### Shows what's missing and why

Library Health counts the files still missing previews, markers, chapter thumbnails, loudness or voice activity, and can
start the work. Setup Health checks each server's settings and offers fixes.

## Where it fits

Only previews are on from the start. You turn on each of the other jobs per server. Chapter thumbnails and loudness need
Plex 1.43.4 or newer.

On Plex, everything except previews is written into Plex's database, so it needs this app on the Plex machine or a
[Plex database node](docs/remote-nodes.md) beside it, on Linux, Windows or a Mac with Apple silicon.

This app works next to Sonarr, Radarr and Tdarr and takes over the server's own preview job. The
[Setup Health](docs/guides/previews-readiness.md) tab says which server settings to turn off and which to leave on. Switching
Jellyfin's trickplay off deletes the previews this app wrote.

If your server's own jobs keep up, you don't need this. See [how it compares](https://mediapreviewgenerator.dev/comparison/).

## Documentation

The docs are also a website: **[mediapreviewgenerator.dev](https://mediapreviewgenerator.dev/)**.

| Page | What's in it |
| --- | --- |
| [Getting started](docs/getting-started.md) | Docker, GPUs, mounts, Unraid, networking |
| [Guides](docs/guides.md) | The web UI, webhooks, schedules, troubleshooting |
| [Nodes](docs/remote-nodes.md) | Another machine's GPU, and Plex on another machine, Windows or macOS |
| [Multi-server](docs/multi-server.md) | Plex, Emby and Jellyfin from one instance |
| [Reference](docs/reference.md) | Every setting, environment variable and API endpoint |
| [FAQ](docs/faq.md) | Windows, GPUs, RAM, skipped files |
| [How it compares](docs/comparison.md) | Plex, Jellyfin and Emby built-in generation, side by side |
| [Skip Intro and Skip Credits](docs/skip-intro-credits.md) | What each server needs, how they're found, limits |

## Support the project

This app is free and MIT licensed.

- [Star it on GitHub](https://github.com/stevezau/media_preview_generator) to help other server owners find it.
- [Buy me a coffee on Ko-fi](https://ko-fi.com/stevezau). No account needed.

## Get help

- Previews don't show up? Open the server's Setup Health tab in the app. It names the setting that's in the way.
- Not sure it's a bug? Ask in [Discussions](https://github.com/stevezau/media_preview_generator/discussions).
- Found a bug? [Open an issue](https://github.com/stevezau/media_preview_generator/issues/new?labels=bug) with the app version and what you tried.

## License

MIT, see [LICENSE](LICENSE). Development is AI-assisted (Claude).

<!-- Amber #a06a00, not the brand #e5a00d: shields.io always draws white text, and white on #e5a00d fails
     contrast. -->
[release-shield]: https://img.shields.io/github/v/release/stevezau/media_preview_generator?style=for-the-badge&label=release&color=a06a00
[release-url]: https://github.com/stevezau/media_preview_generator/releases
[docker-shield]: https://img.shields.io/docker/pulls/stevezzau/media_preview_generator?style=for-the-badge&color=a06a00
[docker-url]: https://hub.docker.com/r/stevezzau/media_preview_generator
[stars-shield]: https://img.shields.io/github/stars/stevezau/media_preview_generator.svg?style=for-the-badge&color=a06a00
[stars-url]: https://github.com/stevezau/media_preview_generator/stargazers
[license-shield]: https://img.shields.io/github/license/stevezau/media_preview_generator.svg?style=for-the-badge&color=a06a00
[license-url]: https://github.com/stevezau/media_preview_generator/blob/main/LICENSE
[ai-shield]: https://img.shields.io/badge/AI--Assisted-Claude-8A2BE2?style=for-the-badge&logo=anthropic&logoColor=white
[ai-url]: #license
