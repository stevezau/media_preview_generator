---
title: Plex, Emby and Jellyfin previews when Sonarr or Radarr import a file
heading: Generate previews as soon as Sonarr or Radarr imports a file
description: Add a Sonarr or Radarr webhook for import and upgrade. Previews are made after a 60 second delay, with retries
  while the server indexes the file.
---

In Sonarr or Radarr, add a **Webhook** connection that points at Media Preview Generator and enable the import and upgrade events. When a file lands, the app waits for the delay (60 seconds by default), then makes previews for just those files and publishes them to every Plex, Emby or Jellyfin server that has the file.

## Set it up

1. In Media Preview Generator, open **Automation → Triggers** and copy the **Radarr** or **Sonarr Webhook URL**.
2. In Radarr or Sonarr, go to **Settings → Connect → + → Webhook**.
3. Paste the URL and enable the events:
   - Radarr: **On Import** and **On Upgrade**.
   - Sonarr: **On File Import** and **On File Upgrade**.
4. For authentication, leave **Username** empty and put your access token or webhook secret in **Password**. If the form has a Headers section, you can use an `X-Auth-Token` header instead.
5. Click **Test**, then **Save**. The test shows up under **Tools → Webhook activity**.

Field-by-field steps: [Configure Radarr](guides.md#configure-radarr) and [Configure Sonarr](guides.md#configure-sonarr). To use a separate secret for webhooks, see [Webhook secret](guides.md#webhook-secret).

> [!TIP]
> Sonarr and Radarr often see paths differently from your media server and from this container, for example `/tv/...` against `/data/tv/...`. Fill in the webhook column of the server's path mapping so the paths line up. See the FAQ entry on the [webhook path column](faq.md#what-is-the-webhook--sonarr--radarr-path-column-for) and [Path mappings](reference.md#path-mappings).

## What the app accepts

- Radarr and Sonarr `Download` events, which cover both imports and upgrades. `Test` events are logged and nothing is processed. Other event types are ignored and logged.
- Sportarr, at `/api/webhooks/sportarr`, with Sonarr-compatible payloads.
- Tdarr, FileFlows and scripts, at the custom endpoint with `{"file_path": "..."}`. Use this when a tool changes a file after import, because Sonarr and Radarr send nothing then ([Custom webhook](guides.md#custom-webhook-tdarr-scripts-etc)).

Payload fields and the one-URL endpoint are in [Webhook endpoints](reference.md#webhook-endpoints).

The app reads the path from `movieFile.path` (Radarr) or `episodeFile.path` (Sonarr), or joins the folder path with `relativePath`. A template or proxy that rewrites the body must keep those fields.

## What happens after the webhook

- Grouping: on the Radarr, Sonarr and Sportarr URLs, files are grouped per source. A group runs once the delay (default 60 seconds) passes with no new files from that source, and each new file restarts the wait. A group also runs 10 minutes after its first file, or after the longest delay in it if that is longer, so a long import doesn't wait forever. A season pack becomes one job. The Delay before processing setting takes 10 to 300 seconds in the web UI, and a `delay` value from 1 to 3600 in the webhook URL overrides it ([Batching and the delay](guides.md#batching-and-the-delay)).
- Finding the servers: Each path is mapped to the container's view, and every configured server whose enabled libraries contain the file gets it. A path outside every enabled library is skipped, not retried.
- Publishing: FFmpeg runs once per file, and each server that owns the file gets its own format ([Output formats for each server type](multi-server.md#per-vendor-output-formats)).
- Priority: New imports run at **High** priority by default (**Settings → Processing options → Job execution → Incoming job priority**). They overtake a running full-library job file by file, without cancelling it ([details](guides.md#letting-new-imports-jump-the-queue)).

## Retries for files the server hasn't indexed yet

Sonarr and Radarr often call the webhook before your media server has scanned the new file. Plex and Emby previews are written from the file, and the server shows them once it has scanned it.

A job waits when the file isn't on disk yet, or when a server has to list the file first (Plex chapter thumbnails, Jellyfin trickplay saved in Jellyfin's config folder). It is retried automatically, as follow-up jobs covering only the files still waiting ([retry queue](multi-server.md#slow-backoff-retry-queue)). Files with a current preview are skipped ([skipping work that's already done](multi-server.md#smart-dedup-skipping-work-thats-already-done)).

To shorten the wait, make sure the server notices new files quickly:

- Plex: turn on **Scan my library automatically** and **Run a partial scan when changes are detected**.
- Emby and Jellyfin: turn on real-time monitoring.

[Setup Health](guides/previews-readiness.md) checks these.

## Upgrades

On an upgrade, Sonarr and Radarr send the new file along with the file it replaced. The app makes previews for the new file. It also removes the previews it made for the old file next to the media (the Emby BIF and the Jellyfin trickplay folder), so stale previews don't pile up. Previews that Emby or Jellyfin made themselves stay, and so do previews from early versions of this app that carry none of its notes (the `.meta` file beside them).

The Plex direct webhook and the Recently added scan only see new library items, not in-place upgrades. For upgrades, the Sonarr/Radarr webhook is the trigger that works ([why](guides.md#auto-trigger-from-plex-no-sonarrradarr)).

## Troubleshooting

- A 401 from the webhook means the token is wrong or missing. Leave Username empty and put the token in Password.
- If Radarr or Sonarr can't reach the URL, use the host's IP or a Docker hostname they can resolve, not `localhost`.
- If the test works but imports do nothing, check that the import events are ticked and that **Enable webhook processing** is on under **Automation → Triggers**.
- If the job sits in Pending, check that **Incoming job priority** is **High**, that processing is not paused (the **Workers** header shows **Resume** while it is), and that a worker group allowed to run previews is available (not outside its hours).

More in the [troubleshooting table](guides.md#troubleshooting).

See also [Plex previews and GPUs](plex-preview-thumbnails-gpu.md), [Faster Jellyfin trickplay](jellyfin-trickplay-gpu.md), [Emby BIF thumbnails](emby-bif-thumbnails-gpu.md) and the [comparison](comparison.md).
