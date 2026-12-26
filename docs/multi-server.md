---
title: Offload previews for Plex, Emby and Jellyfin to one GPU container
heading: One preview job for Plex, Emby and Jellyfin
description: Offload preview generation to another machine and reuse one decode across Plex, Emby and Jellyfin. Check media mounts, output paths and server results.
render_with_liquid: false
---

You can add any number of Plex, Emby and Jellyfin servers to one instance of the app. A file on several servers is processed once and written to each in the format it reads.

## Connect and check your servers

1. [Install the container](getting-started.md). It must reach the same media files your servers use.
2. Open **Servers → Add server**, choose Plex, Emby or Jellyfin, and complete the connection flow. Click **Test connection**, then **Save server**. Repeat for each server. The **Connection** tab of **Edit** holds authentication and the Plex database choice.
3. Click **Edit** on a server card, then open **Libraries** to choose which libraries get previews. Use the **Processing** tab for that server's Intro & Credits and, on a Plex server, chapter thumbnails, loudness and voice activity.
4. Check the **Path mappings** tab when the server and container use different paths. Open **Setup Health** for each server and resolve the output and library checks (see the [Setup Health guide](guides/previews-readiness.md)).
5. Process one movie or episode that is on several servers with **Process a file or folder** on the Dashboard. Choose **All** in the Jobs list and use **Open logs and files** to see each server's result, then check the preview in each server's player.

### Adding a server

In **Servers → Add server**, choose the server type and follow its flow:

- Plex: click **Sign in with Plex** (one sign-in at plex.tv). **Discovered Plex servers** lists every server the account can reach. Pick one to fill in its URL and name, set its Plex config folder, then click **Test connection** and **Save server**. To add a second server from the same account, sign in again after saving the first. You can also enter a server URL and token by hand.
- Emby: enter the server URL, then a username and password or an API key.
- Jellyfin: enter the server URL, then use **Quick Connect**, a username and password, or an API key. A Jellyfin admin must first turn on Quick Connect under **Server → Quick Connect** in Jellyfin. Click **Start Quick Connect** and enter the code it shows in your Jellyfin profile menu, under **Quick Connect**.

To add servers from a script, see [Multi-Media-Server Endpoints](reference.md#multi-media-server-endpoints).

## Offload preview generation to another machine

Either add a [worker node](remote-nodes.md), or install the app itself on the GPU machine. A worker node only needs to read your media. The app keeps every write.

If you install the app there, both machines must reach the same media files, and the container needs network access to each server's API. Map the server's media paths to the paths in this container.

- Plex previews: mount Plex's config folder read-write. The media mount may be read-only. See [the Plex config folder check](guides/previews-readiness.md#plex-config-folder).
- Emby previews: the container needs write access to the media, because the preview file is saved next to each video.
- Jellyfin previews: the default is next to each video as well. [Off-media mode](guides/previews-readiness.md#jellyfin-config-folder) needs a writable Jellyfin config mount and the Media Preview Bridge plugin, and the media may be read-only.
- Plex Intro & Credits and chapter thumbnails: run a [Plex database node](remote-nodes.md) beside Plex.
- Plex loudness: needs Plex 1.43.4 or newer and database access, local or through a Plex database node (version 1.3.0 or newer). A database on a network share is not supported. See [Plex loudness](plex-loudness-normalization.md).
- Plex voice activity (Plex only): needs database access, local or through a Plex database node (version 1.3.0 or newer). See [Plex voice activity](plex-subtitle-auto-sync.md).

A network share or a slow disk can limit speed even when the GPU is idle.

![Servers page with one card each for Plex, Jellyfin and Emby. Each card shows a status dot, an on/off switch, the server URL, how many libraries are enabled, and Edit, Refresh libraries and Delete buttons. An Add server tile sits below.](images/tour-resolve.webp)

The webhook URL for Sonarr, Radarr and the media servers is in **Automation → Triggers**. A Plex server's own webhook is under **Servers → Edit → Webhook & Scanner**.

## Output formats per server
<a id="per-vendor-output-formats"></a>

| Server | What is written | Where |
|---|---|---|
| Plex | BIF bundle | In the Plex config folder: `Media/localhost/{hash}/.../index-sd.bif` |
| Emby | BIF file | Next to the video: `{basename}-320-{interval}.bif` |
| Jellyfin | Trickplay images (JPG sheets of 10×10 thumbnails) | Next to the video: `{basename}.trickplay/320 - 10x10/{0,1,…}.jpg`, or, in off-media mode, in Jellyfin's data folder at `<config>/data/trickplay/<first two characters of the item id>/<item id>/320 - 10x10/` |

Emby and default-layout Jellyfin need the media mounted `:rw`. A `:ro` mount fails each write with "Read-only file system". See [Volume mounts](getting-started.md#volume-mounts).

### Jellyfin off-media mode

Turn on **Store trickplay off the media drive** (**Servers → Edit → Connection** for your Jellyfin server). Previews already next to the media stay until you delete them. The mode needs the Media Preview Bridge plugin, Jellyfin's config folder mounted read-write in this container, and Jellyfin's **Save trickplay images next to media** off. [Setup Health](guides/previews-readiness.md#jellyfin-config-folder) checks each.

### Jellyfin library settings

Each library needs **Enable trickplay image extraction** on, and **Save trickplay images next to media** matching where this app writes. Setup Health shows and changes both: see [Library settings](guides/previews-readiness.md#library-settings).

### Media Preview Bridge plugin

The **Media Preview Bridge** plugin makes new Jellyfin previews appear at once. Install it with one click from the **Setup Health** tab. Without it, they appear later: see [how Jellyfin finds previews without the plugin](guides/previews-readiness.md#jellyfin-without-plugin). More in the [plugin README](https://github.com/stevezau/media_preview_generator/blob/dev/plugins/jellyfin/README.md).

To install the plugin by hand, add this URL in Jellyfin under **Dashboard → Plugins → Repositories**, install **Media Preview Bridge** from the Catalogue and restart Jellyfin. Updates then arrive through Jellyfin's normal plugin updates.

```text
https://mediapreviewgenerator.dev/jellyfin-plugin/manifest.json
```

## Plex generation without waiting for Plex

A Plex preview doesn't need Plex to know the file yet. Start it from **Process a file or folder** or a webhook with a file path. The server, its enabled libraries, path mappings and a writable Plex config folder must be set up. Title searches, library listings and webhooks with only a Plex item ID still need Plex to answer.

Plex may not show a new preview until it has scanned or analysed the file. The app asks Plex to do that. If Plex is offline, the preview shows up after Plex's next scan.

> [!WARNING]
> Plex's **Clean Bundles** task can delete previews for files Plex has not indexed yet. If several Plex servers share one `Media` folder, check each server's libraries before you run it.

## Webhook setup per server
<a id="webhook-configuration-per-vendor"></a>

Set the same URL in every server's webhook settings:

```text
https://<this-app>/api/webhooks/incoming?token=<webhook_secret>
```

Plex needs the `token` query parameter. Other servers can send an `X-Auth-Token` header instead (Emby 4.9 or newer).

| Source | Where to add the webhook |
|---|---|
| Plex | Server settings → Webhooks → Add webhook (needs Plex Pass) |
| Emby | [Your user's preferences → Notifications](#emby-webhook) (needs Emby Premiere) |
| Jellyfin | Install the Jellyfin Webhook plugin, then Plugins → Webhook |
| Sonarr / Radarr | Settings → Connect → +Webhook |

An Emby or Jellyfin event makes previews only for the server that sent it. A Plex event sent to this shared URL makes them
for every server that has the file. To limit it to that Plex server, use **Register with Plex**
([Plex webhook](guides.md#plex-webhook)).

A Sonarr or Radarr webhook makes a job only when they import a file.

### Add the webhook in Emby <a id="emby-webhook"></a>

In Emby's settings, under your user's **Preferences**, open **Notifications**, click **Add Notification** and choose **Webhooks**. In Emby 4.7 and older, open the server dashboard's **Webhooks** page and click **Add Webhook**.

Paste the URL above and tick **New Media Added** under **Events**. No plugin is needed.

To check an Emby or Jellyfin webhook, open **Servers → Edit → Webhook & Scanner**. The card says **Working** once a webhook from that server arrives (Emby's **Test** button counts), or **Rejected** with the reason, such as a wrong secret. A wrong secret shows there only when the webhook uses the URL on that card, not the `/incoming` URL.

The delay before processing, the per-server URL and the path column are covered in [Webhook integration](guides.md#webhook-integration) and [Set a delay per webhook URL](guides.md#set-a-delay-per-webhook-url).

The Jellyfin Webhook plugin's `ItemAdded` template does not include the file path, so the app asks Jellyfin for it. To skip that step, set the plugin's template body to:

```json
{
  "path": "{{Item.Path}}",
  "trigger": "file_added"
}
```

If two servers share the same server identifier (for example cloned VMs), give each its own URL: `POST /api/webhooks/server/<server_id>`.

## Library ownership and retry semantics

What happens when a webhook arrives for a file:

| Situation | Result |
|---|---|
| The path is in no enabled library of this server | The server is skipped for that file. Untick **Previews** for a library in **Servers → Edit → Libraries** and its files are skipped the same way. |
| The path is in an enabled library, but the server hasn't scanned the file yet | Plex and Emby previews are written from the local file. Output that needs the server's item ID waits for the retry queue below. |
| The server is unreachable | Plex and Emby previews can still be written. Anything that needs the server fails or waits for a later scan. |

One server failing does not stop the others. If Jellyfin's write fails, the Emby preview is still saved. The job log shows a result for each server. A server whose preview folder is missing or not mounted fails only its own previews.

## Smart dedup: skipping work that's already done

- Webhooks for the same file close together (for example Sonarr and Plex) share the extracted frames. The cache lasts 1 hour by default.
- A later job skips a file whose preview exists and whose source hasn't changed. A replaced file, such as a Sonarr upgrade, is processed again. For Emby and Jellyfin, a preview the app has no record of counts as current.

To force it, choose **Regenerate all** when you start a job. If Plex isn't showing an existing preview, the app asks Plex to analyze the file.

> [!WARNING]
> Plex remembers where each preview image sits in the file the first time someone views it. After **Regenerate all** replaces a Plex preview that someone has viewed since Plex last started, Plex shows broken preview images for that video until you restart Plex. The job log warns when this can happen.

A failed write leaves the previous preview in place.

## Slow-backoff retry queue

When a server hasn't indexed a file yet, the app retries later. Plex previews don't need this.

The wait before each retry is 1, 2, 5, 15 and then 60 minutes. The default five retries take about 83 minutes in total. Two settings under **Settings → Processing options → Retry policy** change this:

- **Retry count** (default 5, up to 10). Retries after the fifth wait 60 minutes each.
- **Initial retry delay** (default 30 s, range 10 to 300 s). The schedule scales with it: 60 doubles every wait, and 15 or less halves it (30 s, 1 min, 2.5 min and so on).

Each retry is its own job covering only the files still pending. A waiting one shows a **Retry n/N** badge and a countdown such as "Retry starting in 2 min".

![The Jobs queue with four rows: Tears of Steel running at 62%, Sintel pending with Retry 2/5 and Retry starting in 4 min, Big Buck Bunny completed, and Elephants Dream pending](images/tour-retry.webp)

## Setup Health<a id="previews-readiness--the-unified-is-everything-set-up-right-panel"></a>

Open **Servers** and click the red **must fix** or amber **recommended** pill next to a server's name. The [Setup Health guide](guides/previews-readiness.md) describes the checks and fixes.

Turning off Jellyfin's trickplay extraction deletes every preview this app has written, so the app asks you to type `disable trickplay` first. See [Trickplay enabled in Jellyfin](guides/previews-readiness.md#enable-trickplay).

## Inspector (multi-server)

**Tools → Inspector** shows a published preview frame by frame, and the file's intro and credits on each server. See [Inspector](guides.md#inspector).
