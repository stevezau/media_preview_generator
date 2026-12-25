<!-- The Docker Hub "Full Description", synced by CI (ci.yml update-dockerhub-description) on each
     release tag. It is README.md with every link and image made absolute (Docker Hub has no repository
     to resolve a relative path against) and without the badge block or centred HTML. Three differences
     are deliberate: the logo is a sized <img> of the PNG, the captions are _italics_ rather than
     HTML sub tags, and the Image tags section is Docker-only. tests/test_readmes.py fails when the
     sections the two files share drift apart, so edit both. -->

<img src="https://raw.githubusercontent.com/stevezau/media_preview_generator/main/docs/images/icon.png" alt="" width="110" height="110">

# Media Preview Generator

Media Preview Generator makes scrubbing previews and Skip Intro and Skip Credits markers for Plex, Emby and Jellyfin, plus chapter thumbnails, volume levelling and subtitle sync for Plex.
It runs in Docker and uses an NVIDIA, Intel or AMD GPU (NVIDIA only on Windows), or the CPU.

**[Explore the docs »](https://mediapreviewgenerator.dev/)** ·
[Quick start](#quick-start) ·
[How it compares](https://mediapreviewgenerator.dev/comparison/) ·
[Ask a question](https://github.com/stevezau/media_preview_generator/discussions) ·
[Report a bug](https://github.com/stevezau/media_preview_generator/issues/new?labels=bug)

![Tears of Steel in the Plex, Jellyfin and Emby web players, each showing a preview thumbnail over the seek bar](https://raw.githubusercontent.com/stevezau/media_preview_generator/main/docs/images/players-3up.webp)

_Tears of Steel, (CC) Blender Foundation | mango.blender.org,
[CC BY 3.0](https://creativecommons.org/licenses/by/3.0/)._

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
| ![The Dashboard: three connected servers, GPU and CPU workers making previews with speed and ETA, and the job queue](https://raw.githubusercontent.com/stevezau/media_preview_generator/main/docs/images/dashboard.webp) |

| A finished job: one file, previews on all three servers |
| --- |
| ![A completed job's details with the Files tab open: one file marked Generated, with Home Plex, Home Jellyfin and Home Emby listed as its servers](https://raw.githubusercontent.com/stevezau/media_preview_generator/main/docs/images/tour-publish.webp) |

| Automation: the webhook URL to paste into Sonarr or Radarr |
| --- |
| ![The Automation page's Sonarr and Radarr card with the Sonarr webhook URL](https://raw.githubusercontent.com/stevezau/media_preview_generator/main/docs/images/tour-trigger.webp) |

## Features

### Fast previews on your GPU

NVIDIA, Intel or AMD on Linux, NVIDIA on Windows, or the CPU. If one GPU can't read a file, your other GPUs try, then
the CPU. HDR and Dolby Vision previews keep their colors (see [HDR](https://mediapreviewgenerator.dev/hdr-dolby-vision-thumbnails/)).

### Starts when a file arrives

Sonarr, Radarr, Tdarr and your media server can tell the app about new files. Schedules and the Recently added scan
catch the rest, or pick a show, movie or folder yourself. See [webhooks and schedules](https://mediapreviewgenerator.dev/guides/).

### One file, every server

Plex and Emby get BIF files, Jellyfin gets trickplay. Files with current previews are skipped, and a replaced file, such
as a Radarr upgrade, is redone. If a server hasn't picked up a new file yet, the app tries again a few minutes later.

### Skip Intro and Skip Credits

The app finds intros and end credits and sends the markers to each server. Plex needs Plex Pass, Emby needs Premiere
for Skip Intro, and Jellyfin and Emby need this app's plugin. It is off until you turn it on. See
[what each server needs](https://mediapreviewgenerator.dev/skip-intro-credits/).

### Plex chapter thumbnails, loudness and voice activity

Chapter thumbnails fill Plex's chapter menu. Loudness analysis measures each file's audio so Plex can even out volume.
Voice activity lets Plex Pass sync subtitles to the audio. Chapter thumbnails and loudness need Plex 1.43.4 or newer. All
three are off until you turn them on. See [chapter thumbnails](https://mediapreviewgenerator.dev/guides/#plex-chapter-thumbnails),
[loudness](https://mediapreviewgenerator.dev/plex-loudness-normalization/) and [voice activity](https://mediapreviewgenerator.dev/plex-subtitle-auto-sync/).

### Shows what's missing and why

Setup Health checks each server's settings and offers fixes. Library Health counts the files in each library that still
need previews, markers, chapter thumbnails, loudness or voice activity. The Inspector shows one file on every server.

### Runs when and where you choose

Worker groups set which GPUs and CPUs do which jobs, and at what hours. The Pause schedule stops all work in set windows. A GPU
in another machine can join as a [worker node](https://mediapreviewgenerator.dev/remote-nodes/), installed natively on a Mac with Apple silicon.
A Plex database node serves a Plex on another machine, on Windows or on macOS.

Everything else is in the [guides](https://mediapreviewgenerator.dev/guides/).

## Where it fits

Plex Skip Intro and Skip Credits markers, [chapter thumbnails](https://mediapreviewgenerator.dev/guides/#plex-chapter-thumbnails), [loudness](https://mediapreviewgenerator.dev/plex-loudness-normalization/) and [voice activity](https://mediapreviewgenerator.dev/plex-subtitle-auto-sync/) write Plex's database, so they need this app on the Plex machine or a [Plex database node](https://mediapreviewgenerator.dev/remote-nodes/) beside it.

This app sits next to Sonarr, Radarr and Tdarr and takes over the server's own preview job. Once it runs, the server's own
generation is the same work done twice. The [Setup Health](https://mediapreviewgenerator.dev/guides/previews-readiness/) tab says which setting to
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

Docker Compose, Unraid and GPU details: [Getting started](https://mediapreviewgenerator.dev/getting-started/).

## Image tags

| Tag | Source | Use for |
|---|---|---|
| `:latest` | Latest GitHub release | Stable. Recommended. |
| `:X.Y.Z` (version) | A specific release, for example `:5.2.3` | Pinning to a known-good version |
| `:dev` | Every push to `dev` | Newest changes. Can break. |

See the [releases page](https://github.com/stevezau/media_preview_generator/releases) for version history and per-release notes.

## Documentation

The docs are also a website: **[mediapreviewgenerator.dev](https://mediapreviewgenerator.dev/)**.

| Page | What's in it |
| --- | --- |
| [Getting started](https://mediapreviewgenerator.dev/getting-started/) | Docker, GPUs, mounts, Unraid, networking |
| [Guides](https://mediapreviewgenerator.dev/guides/) | The web UI, webhooks, schedules, troubleshooting |
| [Nodes](https://mediapreviewgenerator.dev/remote-nodes/) | Another machine's GPU, and Plex on another machine, Windows or macOS |
| [Multi-server](https://mediapreviewgenerator.dev/multi-server/) | Plex, Emby and Jellyfin from one instance |
| [Reference](https://mediapreviewgenerator.dev/reference/) | Every setting, environment variable and API endpoint |
| [FAQ](https://mediapreviewgenerator.dev/faq/) | Windows, GPUs, RAM, skipped files |
| [How it compares](https://mediapreviewgenerator.dev/comparison/) | Plex, Jellyfin and Emby built-in generation, side by side |
| [Skip Intro and Skip Credits](https://mediapreviewgenerator.dev/skip-intro-credits/) | What each server needs, how they're found, limits |

## Support the project

This app is free and MIT licensed.

- [Star it on GitHub](https://github.com/stevezau/media_preview_generator) to help other server owners find it.
- [Buy me a coffee on Ko-fi](https://ko-fi.com/stevezau). No account needed.

## Get help

- Previews don't show up? Open the server's Setup Health tab in the app. It names the setting that's in the way.
- Not sure it's a bug? Ask in [Discussions](https://github.com/stevezau/media_preview_generator/discussions).
- Found a bug? [Open an issue](https://github.com/stevezau/media_preview_generator/issues/new?labels=bug) with the app version and what you tried.

## License

MIT, see [LICENSE](https://github.com/stevezau/media_preview_generator/blob/main/LICENSE). Development is AI-assisted (Claude).
