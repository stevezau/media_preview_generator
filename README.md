<!-- PROJECT SHIELDS: reference-style (defined at the bottom), amber like the docs site. -->
<div align="center">

[![Build][build-shield]][build-url]
[![Release][release-shield]][release-url]
[![Coverage][codecov-shield]][codecov-url]
[![Docker Pulls][docker-shield]][docker-url]
[![Image Size][size-shield]][docker-url]
[![Stargazers][stars-shield]][stars-url]
[![Issues][issues-shield]][issues-url]
[![MIT License][license-shield]][license-url]
[![AI-Assisted][ai-shield]][ai-url]
[![Buy me a coffee][kofi-shield]][kofi-url]

</div>

<div align="center">
  <img src="docs/images/icon.svg" alt="" width="110" height="110">

  <h1 align="center">Media Preview Generator</h1>

  <p align="center">
    Media Preview Generator makes scrubbing previews and Skip Intro and Skip Credits markers for Plex, Emby and Jellyfin, plus chapter thumbnails, volume levelling and subtitle sync for Plex.
    It runs in Docker and uses an NVIDIA, Intel or AMD GPU (NVIDIA only on Windows), or the CPU.
    <br />
    <br />
    <a href="https://mediapreviewgenerator.dev/"><strong>Explore the docs »</strong></a>
    <br />
    <br />
    <a href="#quick-start">Quick start</a>
    &middot;
    <a href="https://mediapreviewgenerator.dev/comparison/">How it compares</a>
    &middot;
    <a href="https://github.com/stevezau/media_preview_generator/discussions">Ask a question</a>
    &middot;
    <a href="https://github.com/stevezau/media_preview_generator/issues/new?labels=bug">Report a bug</a>
  </p>
</div>

![Tears of Steel in the Plex, Jellyfin and Emby web players, each showing a preview thumbnail over the seek bar](docs/images/players-3up.webp)

<sub>Tears of Steel, (CC) Blender Foundation | mango.blender.org,
[CC BY 3.0](https://creativecommons.org/licenses/by/3.0/).</sub>

## What it does

Plex, Emby and Jellyfin make previews inside the server, mostly on the CPU and on a schedule. On a big library that
takes days, and the episode that arrived tonight has a blank timeline until the next maintenance window.

This app makes the previews on your GPU as each file arrives, for example when Sonarr or Radarr imports it. When more
than one server holds the file, it decodes the file once and writes each server's own format.

It also finds each file's intro and end credits once and sends the markers to every server that has the file. When it
isn't sure, it sends nothing. You can add or adjust a marker in the Inspector.

## What it looks like

| Dashboard |
| --- |
| ![The Dashboard: three connected servers, GPU and CPU workers making previews with speed and ETA, and the job queue](docs/images/dashboard.webp) |

| A finished job: one file, previews on all three servers |
| --- |
| ![A completed job's details with the Files tab open: one file marked Generated, with Home Plex, Home Jellyfin and Home Emby listed as its servers](docs/images/tour-publish.webp) |

| Automation: the webhook URL to paste into Sonarr or Radarr |
| --- |
| ![The Automation page's Sonarr and Radarr card with the Sonarr webhook URL](docs/images/tour-trigger.webp) |

## Features

### Fast previews on your GPU

NVIDIA, Intel or AMD on Linux, NVIDIA on Windows, or the CPU. If one GPU can't read a file, your other GPUs try, then
the CPU. HDR and Dolby Vision previews keep their colors (see [HDR](docs/hdr-dolby-vision-thumbnails.md)).

### Starts when a file arrives

Sonarr, Radarr, Tdarr and your media server can tell the app about new files. Schedules and the Recently added scan
catch the rest, or pick a show, movie or folder yourself. See [webhooks and schedules](docs/guides.md).

### One file, every server

Plex and Emby get BIF files, Jellyfin gets trickplay. Files with current previews are skipped, and a replaced file, such
as a Radarr upgrade, is redone. If a server hasn't picked up a new file yet, the app tries again a few minutes later.

### Skip Intro and Skip Credits

The app finds intros and end credits and sends the markers to each server. Plex needs Plex Pass, Emby needs Premiere
for Skip Intro, and Jellyfin and Emby need this app's plugin. It is off until you turn it on. See
[what each server needs](docs/skip-intro-credits.md).

### Plex chapter thumbnails, loudness and voice activity

Chapter thumbnails fill Plex's chapter menu. Loudness analysis measures each file's audio so Plex can even out volume.
Voice activity lets Plex Pass sync subtitles to the audio. Chapter thumbnails and loudness need Plex 1.43.4 or newer. All
three are off until you turn them on. See [chapter thumbnails](docs/guides.md#plex-chapter-thumbnails),
[loudness](docs/plex-loudness-normalization.md) and [voice activity](docs/plex-subtitle-auto-sync.md).

### Shows what's missing and why

Setup Health checks each server's settings and offers fixes. Library Health counts the files in each library that still
need previews, markers, chapter thumbnails, loudness or voice activity. The Inspector shows one file on every server.

### Runs when and where you choose

Worker groups set which GPUs and CPUs do which jobs, and at what hours. The Pause schedule stops all work in set windows. A GPU
in another machine can join as a [worker node](docs/remote-nodes.md), installed natively on a Mac with Apple silicon.
A Plex database node serves a Plex on another machine, on Windows or on macOS.

Everything else is in the [guides](docs/guides.md).

## Where it fits

Plex Skip Intro and Skip Credits markers, [chapter thumbnails](https://mediapreviewgenerator.dev/guides/#plex-chapter-thumbnails), [loudness](https://mediapreviewgenerator.dev/plex-loudness-normalization/) and [voice activity](https://mediapreviewgenerator.dev/plex-subtitle-auto-sync/) write Plex's database, so they need this app on the Plex machine or a [Plex database node](docs/remote-nodes.md) beside it.

This app sits next to Sonarr, Radarr and Tdarr and takes over the server's own preview job. Once it runs, the server's own
generation is the same work done twice. The [Setup Health](docs/guides/previews-readiness.md) tab says which setting to
turn off on each server and which to leave on. Switching Jellyfin's trickplay off deletes the previews this app wrote.

If your server's own generator keeps up, you don't need this. See [how it compares](https://mediapreviewgenerator.dev/comparison/).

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

- Intel or AMD: keep `--device /dev/dri` as above. NVIDIA: use `--gpus all -e NVIDIA_VISIBLE_DEVICES=all -e NVIDIA_DRIVER_CAPABILITIES=all` instead. No GPU, or on Windows or macOS: delete the `--device /dev/dri` line.
- Plex writes into `/plex`, so the media mount can be `:ro`. Emby, and Jellyfin in its default layout, write next to each video, so for them the media mount must be read-write. Without Plex, drop the `/plex` mount.
- Open `http://YOUR_IP:8080` and sign in with the access token saved in `auth.json` in your app config folder (or set your own with `-e WEB_AUTH_TOKEN=...`). Then follow the setup wizard.
- The Docker Hub account is `stevezzau` (two z's), so the image is `stevezzau/media_preview_generator`. The old `plex_generate_vid_previews` image gets no updates. Switch to this one.

Docker Compose, Unraid and GPU details: [Getting started](docs/getting-started.md).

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
     contrast. Value badges take `color=`; build, coverage and issues take `labelColor=` so their message
     keeps its status colour (a red build must still look red). The build badge follows pushes to `dev`,
     because CI doesn't run on pushes to `main`: a `branch=main` badge would show one old run forever. -->
[build-shield]: https://img.shields.io/github/actions/workflow/status/stevezau/media_preview_generator/ci.yml?branch=dev&event=push&style=for-the-badge&label=build&labelColor=a06a00
[build-url]: https://github.com/stevezau/media_preview_generator/actions/workflows/ci.yml?query=branch%3Adev+event%3Apush
[release-shield]: https://img.shields.io/github/v/release/stevezau/media_preview_generator?style=for-the-badge&label=release&color=a06a00
[release-url]: https://github.com/stevezau/media_preview_generator/releases
[codecov-shield]: https://img.shields.io/codecov/c/github/stevezau/media_preview_generator?style=for-the-badge&labelColor=a06a00
[codecov-url]: https://codecov.io/gh/stevezau/media_preview_generator
[docker-shield]: https://img.shields.io/docker/pulls/stevezzau/media_preview_generator?style=for-the-badge&color=a06a00
[docker-url]: https://hub.docker.com/r/stevezzau/media_preview_generator
[size-shield]: https://img.shields.io/docker/image-size/stevezzau/media_preview_generator/latest?style=for-the-badge&label=image&color=a06a00
[stars-shield]: https://img.shields.io/github/stars/stevezau/media_preview_generator.svg?style=for-the-badge&color=a06a00
[stars-url]: https://github.com/stevezau/media_preview_generator/stargazers
[issues-shield]: https://img.shields.io/github/issues/stevezau/media_preview_generator.svg?style=for-the-badge&labelColor=a06a00
[issues-url]: https://github.com/stevezau/media_preview_generator/issues
[license-shield]: https://img.shields.io/github/license/stevezau/media_preview_generator.svg?style=for-the-badge&color=a06a00
[license-url]: https://github.com/stevezau/media_preview_generator/blob/main/LICENSE
[ai-shield]: https://img.shields.io/badge/AI--Assisted-Claude-8A2BE2?style=for-the-badge&logo=anthropic&logoColor=white
[ai-url]: #license
[kofi-shield]: https://img.shields.io/badge/Buy%20me%20a%20coffee-FF5E5B?style=for-the-badge&logo=kofi&logoColor=white
[kofi-url]: https://ko-fi.com/stevezau
