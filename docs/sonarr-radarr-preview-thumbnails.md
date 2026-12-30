---
title: Plex, Emby and Jellyfin previews when Sonarr or Radarr import a file
heading: Generate previews as soon as Sonarr or Radarr imports a file
description: Add a Sonarr or Radarr webhook for import and upgrade. Previews are made after a 60 second delay, with retries
  while the server indexes the file.
---

Add a **Webhook** connection in Sonarr or Radarr that points at Media Preview Generator. After an import or upgrade, the
app waits 60 seconds (by default), then makes previews for the new file on every Plex, Emby or Jellyfin server that has
it.

## Set it up

1. In Media Preview Generator, open **Automation → Triggers** and copy the **Radarr** or **Sonarr Webhook URL**.
2. In Radarr or Sonarr, go to **Settings → Connect → + → Webhook**.
3. Paste the URL and enable the events:
   - Radarr: **On Import** and **On Upgrade**.
   - Sonarr: **On File Import** and **On File Upgrade**.
4. Leave **Username** empty and put your access token or [webhook secret](guides.md#webhook-secret) in **Password**.
5. Click **Test**, then **Save**. The test shows up under **Tools → Webhook activity**.

Every field is listed in [Configure Radarr](guides.md#configure-radarr) and [Configure Sonarr](guides.md#configure-sonarr).

> [!TIP]
> Sonarr and Radarr may see a different path to the same file, for example `/tv/...` where this container has
> `/data/tv/...`. Fill in the webhook column of the server's path mappings so they line up. See the
> [webhook path column](faq.md#what-is-the-webhook--sonarr--radarr-path-column-for) and
> [Path mappings](reference.md#path-mappings).

## What the app accepts

| Sender | What it sends |
|---|---|
| Radarr and Sonarr | `Download` events, which cover imports and upgrades |
| Sportarr | Sonarr-style events at `/api/webhooks/sportarr` |
| Tdarr, FileFlows and scripts | `{"file_path": "..."}` at the [custom webhook](guides.md#custom-webhook-tdarr-scripts-etc) |

`Test` events only check the connection, and other event types are ignored.

The app reads the path from `movieFile.path` (Radarr) or `episodeFile.path` (Sonarr), or joins the folder path with
`relativePath`. If a template or proxy rewrites the body, it must keep those fields. Payload fields and the one-URL
endpoint are in [Webhook endpoints](reference.md#webhook-endpoints).

## What happens after the webhook

1. Files that arrive close together become one job, so a season pack is one job. See
   [Batching and the delay](guides.md#batching-and-the-delay).
2. The app maps the path and picks every server with an enabled library that holds the file. A file outside every
   enabled library is skipped and not retried.
3. FFmpeg reads the file once, and each server gets [its own format](multi-server.md#per-vendor-output-formats).

New imports run at **High** priority by default, so they
[go ahead of a full-library job](guides.md#letting-new-imports-jump-the-queue).

## Retries for files the server hasn't indexed yet

Sonarr and Radarr often call before your media server has scanned the new file. Plex and Emby previews are still written
straight away, and the server shows them once it has scanned the file.

The app [retries](multi-server.md#slow-backoff-retry-queue) only the files that are still waiting:

- The file isn't on disk yet.
- The server has to list the file first. This applies to Intro & Credits, loudness analysis, voice activity and Plex
  chapter thumbnails. It also applies to Jellyfin previews when the server uses the Media Preview Bridge plugin or keeps
  them off the media drive.

To shorten the wait, have the server notice new files quickly. [Setup Health](guides/previews-readiness.md) checks these
settings:

- Plex: **Scan my library automatically** and **Run a partial scan when changes are detected**.
- Emby and Jellyfin: real-time monitoring.

## Upgrades

On an upgrade, the app makes previews for the new file. It also removes the previews it made next to the old file (the
Emby BIF and the Jellyfin trickplay folder).

Previews that Emby or Jellyfin made themselves stay. So do previews that have no `.meta` file from this app beside them.

The Plex webhook and the Recently added scan [don't see upgrades](guides.md#auto-trigger-from-plex-no-sonarrradarr), so
use the Sonarr or Radarr webhook for them.

## Troubleshooting

| Problem | What to do |
|---|---|
| The webhook returns 401 | Leave **Username** empty and put the token in **Password**. |
| Radarr or Sonarr can't reach the URL | Use the host's IP or a Docker hostname they can resolve, not `localhost`. |
| The test works but imports do nothing | Tick the import events, and turn on **Enable webhook processing** under **Automation → Triggers**. |
| The job sits in Pending | Check the three things below. |

For a Pending job, check that:

- **Settings → Processing options → Job execution → Incoming job priority** is **High**.
- Processing isn't paused. The **Workers** header shows **Resume** while it is.
- A worker group that runs previews is inside its hours.

More in the [troubleshooting table](guides.md#troubleshooting).
