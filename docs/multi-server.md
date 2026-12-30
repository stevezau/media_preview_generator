---
title: Offload previews for Plex, Emby and Jellyfin to one GPU container
heading: One preview job for Plex, Emby and Jellyfin
description: Offload preview generation to another machine and reuse one decode across Plex, Emby and Jellyfin. Check media mounts, output paths and server results.
render_with_liquid: false
---

You can add any number of Plex, Emby and Jellyfin servers to one instance of the app. A file on several servers is processed once and written to each in the format it reads.

## Connect and check your servers

1. [Install the container](getting-started.md). It must reach the same media files your servers use.
2. [Add each server](#adding-a-server) under **Servers → Add server**.
3. Click **Edit** on a server card, open **Libraries** and choose which libraries get previews.
4. If the server and this container use different paths, set them on the **Path mappings** tab.
5. Open **Setup Health** for each server and fix what it reports ([Setup Health guide](guides/previews-readiness.md)).
6. On the Dashboard, use **Process a file or folder** on one movie or episode that is on several servers.
7. In the Jobs list, choose **All** and click **Open logs and files** to see each server's result.
8. Check the preview in each server's player.

The **Processing** tab of **Edit** turns on Intro & Credits and, for Plex, chapter thumbnails, loudness and voice activity.

### Adding a server

Choose the server type, follow its steps, then click **Test connection** and **Save server**.

#### Add a Plex server

1. Click **Sign in with Plex** and sign in at plex.tv.
2. Under **Discovered Plex servers**, pick a server. This fills in its URL and name.
3. Set its **Plex config folder**.

To add a second server from the same account, save the first, then sign in again. You can also type a URL and token
yourself.

#### Add an Emby server

Enter the server URL, then a username and password or an API key.

#### Add a Jellyfin server

Enter the server URL, then use **Quick Connect**, a username and password, or an API key. For Quick Connect:

1. In Jellyfin, an admin turns it on under **Server → Quick Connect**.
2. In this app, click **Start Quick Connect**.
3. Enter the code it shows in your Jellyfin profile menu, under **Quick Connect**.

To add servers from a script, see [Multi-Media-Server Endpoints](reference.md#multi-media-server-endpoints).

## Offload preview generation to another machine

You have two choices:

- Add a [worker node](remote-nodes.md). It only needs to read your media, and the app does all the writing.
- Install the app itself on the GPU machine.

If you install the app there, it needs the same media files as your servers and network access to each server. Map the
server's media paths to the paths in this container.

| Feature | What the app needs |
|---|---|
| Plex previews | Plex's config folder mounted read-write ([check](guides/previews-readiness.md#plex-config-folder)) |
| Emby previews | Write access to the media |
| Jellyfin previews | Write access to the media, or [off-media mode](#jellyfin-off-media-mode) |
| Plex Intro & Credits and chapter thumbnails | A [Plex database node](remote-nodes.md) beside Plex |
| [Plex loudness](plex-loudness-normalization.md) | Database access, and Plex 1.43.4 or newer |
| [Plex voice activity](plex-subtitle-auto-sync.md) | Database access |

Database access means Plex's database on the same machine, or a Plex database node (version 1.3.0 or newer) beside Plex.
A database on a network share is not supported.

A network share or a slow disk can limit speed even when the GPU is idle.

![Servers page with one card each for Plex, Jellyfin and Emby. Each card shows a status dot, an on/off switch, the server URL, its Setup Health status, its libraries, what it sends, and Edit, Refresh libraries and Delete buttons.](images/tour-resolve.webp)

The webhook URL for Sonarr, Radarr and the media servers is in **Automation → Triggers**. A Plex server's own webhook is under **Servers → Edit → Webhook & Scanner**.

## Output formats per server
<a id="per-vendor-output-formats"></a>

| Server | What is written | Where |
|---|---|---|
| Plex | A BIF file | In the Plex config folder |
| Emby | A BIF file | Next to the video |
| Jellyfin | Trickplay images (JPG sheets of 10×10 thumbnails) | Next to the video, or in Jellyfin's config folder with [off-media mode](#jellyfin-off-media-mode) |

These are the exact paths, for a movie called `Movie (2010).mkv` and a 10 second interval:

```text
Plex:                 <config>/Media/localhost/<hash>/.../index-sd.bif
Emby:                 Movie (2010)-320-10.bif
Jellyfin:             Movie (2010).trickplay/320 - 10x10/0.jpg
Jellyfin, off-media:  <config>/data/trickplay/<first two characters of the item id>/<item id>/320 - 10x10/0.jpg
```

Emby previews, and Jellyfin previews saved next to the media, need the media mounted `:rw`. A `:ro` mount fails each
write with "Read-only file system". See [Volume mounts](getting-started.md#volume-mounts).

### Jellyfin off-media mode

This mode saves trickplay in Jellyfin's config folder, so the media can be read-only. Turn on **Store trickplay off the
media drive** under **Servers → Edit → Connection** for your Jellyfin server.

It needs the Media Preview Bridge plugin and a read-write mount of Jellyfin's config folder. See
[the full setup](guides/previews-readiness.md#jellyfin-config-folder).

Previews already next to the media stay until you delete them.

### Jellyfin library settings

Each library needs **Enable trickplay image extraction** on. **Save trickplay images next to media** must match where
this app writes. Setup Health checks and changes both ([Library settings](guides/previews-readiness.md#library-settings)).

### Media Preview Bridge plugin

With this plugin, new Jellyfin previews appear at once. Without it,
[they appear later](guides/previews-readiness.md#jellyfin-without-plugin).

To install it, use the button on the **Setup Health** tab. To install it by hand:

1. In Jellyfin, open **Dashboard → Plugins → Repositories** and add this URL:

   ```text
   https://mediapreviewgenerator.dev/jellyfin-plugin/manifest.json
   ```

2. Install **Media Preview Bridge** from the Catalogue.
3. Restart Jellyfin.

Updates arrive through Jellyfin's normal plugin updates. More in the
[plugin README](https://github.com/stevezau/media_preview_generator/blob/dev/plugins/jellyfin/README.md).

## Plex generation without waiting for Plex

A Plex preview can be made before Plex knows the file. Start it with **Process a file or folder**, or a webhook that
sends a file path.

You need the server, its enabled libraries, path mappings and a writable Plex config folder set up. Title searches,
library listings and webhooks that send only a Plex item ID still need Plex to answer.

Plex may not show a new preview until it has scanned or analysed the file, and the app asks it to. If Plex is offline,
the preview shows after Plex's next scan.

> [!WARNING]
> Plex's **Clean Bundles** task can delete previews for files Plex has not indexed yet. If several Plex servers share one `Media` folder, check each server's libraries before you run it.

## Webhook setup per server
<a id="webhook-configuration-per-vendor"></a>

One URL works for every server:

```text
https://<this-app>/api/webhooks/incoming?token=<webhook_secret>
```

Plex needs the `token` in the URL. Emby 4.9 or newer and Jellyfin can send an `X-Auth-Token` header instead.

| Source | Where to add the webhook |
|---|---|
| Plex | Server settings → Webhooks → Add webhook (needs Plex Pass) |
| Emby | [Your user's preferences → Notifications](#emby-webhook) (needs Emby Premiere) |
| Jellyfin | [The Jellyfin Webhook plugin](#add-the-webhook-in-jellyfin) |
| Sonarr / Radarr | Settings → Connect → +Webhook ([steps](guides.md#configure-radarr)) |

| Webhook from | Previews are made for |
|---|---|
| Emby or Jellyfin | The server that sent it |
| Plex, on this URL | Every server that has the file |
| Plex, set up with **Register with Plex** ([Plex webhook](guides.md#plex-webhook)) | That Plex server only |
| Sonarr or Radarr, on import | Every server that has the file |

### Add the webhook in Emby <a id="emby-webhook"></a>

1. In Emby's settings, under your user's **Preferences**, open **Notifications**. In Emby 4.7 and older, open the server
   dashboard's **Webhooks** page instead.
2. Click **Add Notification** and choose **Webhooks** (**Add Webhook** in 4.7 and older).
3. Paste the URL above.
4. Under **Events**, tick **New Media Added**.

Emby needs no plugin for this.

### Add the webhook in Jellyfin

1. In Jellyfin, install the **Webhook** plugin from the Catalogue and restart Jellyfin.
2. Open **Dashboard → Plugins → Webhook** and click **Add Generic Destination**.
3. Paste the URL above.
4. Tick **Item Added**, **Movies** and **Episodes**.
5. Tick **Send All Properties (ignores template)**.
6. Save.

The plugin has no `{{Item.Path}}` value. If your template uses it, the app gets an empty path and ignores the webhook,
so tick **Send All Properties** instead.

### Check an Emby or Jellyfin webhook

Open **Servers → Edit → Webhook & Scanner**. The card says **Working** once a webhook from that server arrives (Emby's
**Test** button counts).

It says **Rejected**, with the reason, if the secret is wrong. That only shows for the URL on the card, not the
`/incoming` URL.

If two servers share the same server identifier (cloned VMs, say), give each its own URL:
`POST /api/webhooks/server/<server_id>`.

For the delay, see [Set a delay per webhook URL](guides.md#set-a-delay-per-webhook-url). For paths and everything else,
see [Webhook integration](guides.md#webhook-integration).

## Library ownership and retry semantics

What happens to each server when a webhook arrives for a file:

| Situation | Result |
|---|---|
| The path is in no library of this server with **Previews** on | The server is skipped for that file. |
| The server hasn't scanned the file yet | Previews are written anyway, except Jellyfin's in off-media mode. Those, Jellyfin's plugin step and Plex chapter thumbnails are retried. |
| The server is unreachable | Plex and Emby previews can still be written. The rest fails or waits. |

One server failing doesn't stop the others. If Jellyfin's write fails, or its preview folder isn't mounted, the Emby
preview is still saved. The job log shows a result for each server.

## Smart dedup: skipping work that's already done

- Webhooks for the same file close together (Sonarr and Plex, say) share the extracted frames. The cache lasts 1 hour
  by default.
- A later job skips a file whose preview exists and whose source hasn't changed. A replaced file, such as a Sonarr
  upgrade, is processed again.
- For Emby and Jellyfin, a preview the app has no record of counts as current.

To make previews again, choose **Regenerate all** when you start a job. If Plex isn't showing an existing preview, the
app asks Plex to analyse the file.

> [!WARNING]
> Plex remembers the layout of a preview file once someone views it. If you use **Regenerate all** on a preview viewed
> since Plex last started, that video shows broken preview images until you restart Plex. The job log warns you.

A failed write leaves the previous preview in place.

## Slow-backoff retry queue

When a server hasn't indexed a file yet, the app retries later. Plex previews don't need this.

The waits before the retries are 1, 2, 5, 15 and 60 minutes, about 83 minutes in total. Change this under
**Settings → Processing options → Retry policy**:

| Setting | Default | What it does |
|---|---|---|
| **Retry count** | 5 | 0 to 10. 0 turns retries off. |
| **Initial retry delay** | 30 s | 10 to 300 s. Scales every wait. |

Retries after the fifth wait as long as the fifth. A delay of 60 s doubles every wait, and 15 s or less halves them.

A retry covers only the files still waiting. The job keeps its row in the jobs list, with a **Retry n/N** badge and a
countdown such as "Retry starting in 2 min". Hover over the countdown to see why it waits.

![The Jobs queue with four rows: Tears of Steel running at 62%, Sintel pending with Retry 2/5 and Retry starting in 4 min, Big Buck Bunny completed, and Elephants Dream pending](images/tour-retry.webp)

## Setup Health<a id="previews-readiness--the-unified-is-everything-set-up-right-panel"></a>

Open **Servers** and click the red **must fix** or amber **recommended** pill next to a server's name. The
[Setup Health guide](guides/previews-readiness.md) describes the checks and fixes.

> [!WARNING]
> Turning off Jellyfin's **Enable trickplay image extraction** deletes every preview this app has written. See
> [Trickplay enabled in Jellyfin](guides/previews-readiness.md#enable-trickplay).

## Inspector (multi-server)

**Tools → Inspector** shows a published preview frame by frame, and the file's intro and credits on each server. See [Inspector](guides.md#inspector).
