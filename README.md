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
    Media Preview Generator makes scrubbing previews and Skip Intro and Skip Credits markers for Plex, Emby and Jellyfin.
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

<sub>Plex, Jellyfin and Emby web players on test servers, each paused mid-scrub on the same film. The
thumbnails were made by this app. Tears of Steel, (CC) Blender Foundation | mango.blender.org,
[CC BY 3.0](https://creativecommons.org/licenses/by/3.0/).</sub>

## What it does

Plex, Emby and Jellyfin make previews inside the server, mostly on the CPU and on a schedule. On a big library that
takes days, and the episode that arrived tonight has a blank timeline until the next maintenance window.

This app makes the previews on your GPU as each file arrives, for example when Sonarr or Radarr imports it. When more
than one server holds the file, it decodes the file once and writes each server's own format.

It also finds each file's intro and end credits once and sends the markers to every server that has the file. When it
isn't sure, it sends nothing. You can add or adjust a marker in the Inspector.

The GPU can be in another machine. Add it as a [worker node](docs/remote-nodes.md); the app keeps the queue and every write.

## What it looks like

| It finds every server with that file |
| --- |
| ![Servers page with one card each for Home Plex, Home Jellyfin and Home Emby, each showing its address and enabled libraries](docs/images/tour-resolve.webp) |

| One decode per file |
| --- |
| ![Workers panel as a table: busy GPU and CPU workers with percent, speed and ETA, idle workers folded into one line, and a worker group on the gpu-box node](docs/images/tour-extract.webp) |

| Each server gets its own format |
| --- |
| ![A completed job's details with the Files tab open: one file marked Generated, with Home Plex, Home Jellyfin and Home Emby listed as its servers](docs/images/tour-publish.webp) |

| It waits for slow servers |
| --- |
| ![The Jobs queue with four rows: Tears of Steel running at 62%, Sintel pending with Retry 2/5 and Retry starting in 4 min, Big Buck Bunny completed, and Elephants Dream pending](docs/images/tour-retry.webp) |

<sub>App screenshots come from a test setup with made-up servers; the job titles are open films.</sub>

## Features

### GPU first, CPU when needed

- NVIDIA, Intel and AMD GPUs on Linux. NVIDIA on Windows through WSL2.
- Worker groups set each group's devices, job types, worker count and weekly hours. See the [worker guide](docs/guides.md#worker-groups-and-availability).
- A GPU or CPU on another machine works as a worker node. For a Plex on another machine, including Plex on Windows, a Plex database node opens Plex's database beside Plex. See the [nodes guide](docs/remote-nodes.md).
- A file one GPU can't decode tries your other GPUs first, then the CPU.
- When a file's key-frame spacing allows it, the app jumps between key frames instead of decoding every frame.

### Starts on its own

- Webhooks from Sonarr, Radarr, Sportarr, Tdarr, FileFlows, Plex (Plex Pass), Emby (Premiere) and Jellyfin, or any JSON with a path. Sonarr, Radarr and the three servers can share one URL.
- Recently added scans and cron or interval schedules.
- Search your servers by title (a whole show, a movie or one episode), or browse the media folders, and make previews for just those.
- File and folder jobs and path-based webhooks make previews without waiting for a Plex scan, even while Plex is offline or hasn't indexed the file.
- While a server indexes a new file, the app retries after 1, 2, 5, 15 and 60 minutes by default. It skips files whose previews are current.

### One decode for every server

- Plex gets a BIF in Plex's config folder. Emby gets a BIF next to the video. Jellyfin gets trickplay tiles next to the video, or in Jellyfin's data folder with the Media Preview Bridge plugin.
- Setup Health checks each server's settings and offers fixes one library at a time.
- Filter manual or scheduled jobs by date added, keep the most recent X available TV seasons, or select a movie release-year range. Filters can be combined, and files with current previews are skipped. See the [library scan guide](docs/guides.md#choosing-media-for-a-library-scan).
- HDR10, HLG and HDR10+ are tone-mapped to the right colours. Dolby Vision profiles 7 and 8 use their HDR10 layer. Profile 5 needs a GPU with a hardware Vulkan driver.

### Skip Intro and Skip Credits

The app finds intros and end credits from the file's chapters, online skip databases (TheIntroDB, IntroDB.app, SkipDB), the season's theme song or the credit roll itself (read on the GPU when that's faster). Then it sends the markers to every server. It is off until you [turn it on](docs/guides.md#turning-it-on) for a server.

- Setup Health checks each server's Intro & Credits setup.
- Tools → Inspector adjusts, adds and locks a file's markers by hand.
- Plex needs Plex Pass on the server and for viewers (or their Plex Home). The app runs on the Plex machine, or next to it through a [Plex database node](docs/guides.md#plex-on-another-machine-the-plex-database-node).
- Jellyfin needs 10.11 or 12.0 and the Media Preview Bridge plugin, the same plugin off-media trickplay uses. Previews alone need Jellyfin 10.10 or newer.
- Emby needs 4.9 or 4.10 and the Media Preview Bridge for Emby plugin. Skip Intro needs Emby Premiere. Skip Credits doesn't.

### Plex loudness

Loudness analysis measures audio tracks on CPU worker groups and stores the results in Plex. It is off until you [turn it on](docs/plex-loudness-normalization.md) for a Plex 1.43.4.x, 1.43.5.x or 1.43.6.x server. It is independent of Intro & Credits.

## Where it fits

Plex [chapter thumbnails](https://mediapreviewgenerator.dev/guides/#plex-chapter-thumbnails) and [loudness](https://mediapreviewgenerator.dev/plex-loudness-normalization/) write Plex's database, so they need this app on the Plex machine or a [Plex database node](docs/remote-nodes.md) beside it.

This app sits next to Sonarr, Radarr and Tdarr and takes over the server's own preview job. Once it runs, the server's own
generation is the same work done twice. The [Setup Health](docs/guides/previews-readiness.md) tab says which setting to
turn off on each server and which to leave on. Switching Jellyfin's trickplay off deletes the tiles this app wrote.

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
| [Remote nodes](docs/remote-nodes.md) | Another machine's GPU, and Plex on another machine or Windows |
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
