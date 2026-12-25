---
title: Offload previews for Plex, Emby and Jellyfin to one GPU container
heading: One preview job for Plex, Emby and Jellyfin
description: Offload preview generation to another machine and reuse one decode across Plex, Emby and Jellyfin. Check media mounts, output paths and server results.
render_with_liquid: false
---

You can add any number of Plex, Emby and Jellyfin servers to one instance of the app. A file that is on several servers is processed once, and the result is written to each server in the format that server reads.

## Connect and check your servers

1. [Install the container](getting-started.md) where you want the processing to run. Its media paths and output mounts must reach the same files your servers use.
2. Open **Servers → Add server**, choose Plex, Emby or Jellyfin, and complete the connection flow. Click **Test connection**, then **Save server**. Repeat for each server. The **Connection** tab of **Edit** holds authentication and the Plex database choice.
3. Click **Edit** on a server card, then open **Libraries** to choose which libraries get previews. Use the **Processing** tab for that server's Intro & Credits and, on a Plex server, chapter thumbnails, loudness and voice activity.
4. Check the **Path mappings** tab when the server and container use different paths. Open **Setup Health** for each server and resolve the output and library checks (see the [Setup Health guide](guides/previews-readiness.md)).
5. Process one movie or episode that is on several servers with **Process a file or folder** on the Dashboard. Choose **All** in the Jobs list and open the job's details to see the result for each server, then check the preview in each server's player. **Open logs and files** shows the result for each file when one server is waiting or failed.

### Adding a server

In **Servers → Add server**, choose the server type and follow its flow:

- Plex: click **Sign in with Plex** (one sign-in at plex.tv). **Discovered Plex servers** lists every server the account can reach. Pick one to fill in its URL and name, set its Plex config folder, then click **Test connection** and **Save server**. To add a second server from the same account, sign in again after saving the first. You can also enter a server URL and token by hand.
- Emby: enter the server URL, then a username and password or an API key.
- Jellyfin: enter the server URL, then use **Quick Connect**, a username and password, or an API key. A Jellyfin admin must first turn on Quick Connect under **Server → Quick Connect** in Jellyfin. Click **Start Quick Connect** and enter the code it shows in your Jellyfin profile menu, under **Quick Connect**.

To add servers from a script, see [Multi-Media-Server Endpoints](reference.md#multi-media-server-endpoints).

## Offload preview generation to another machine

Use a [worker node](remote-nodes.md). The app stays where it is and hands the heavy work to the other machine's GPU, which only needs to read your media. The app keeps every write.

Or install the app on the GPU machine and leave Plex, Emby or Jellyfin on the media server. Both machines must reach the same media files, and the container needs network access to each server's API. Map the server's media paths to the paths inside this container.

- Plex previews: mount Plex's config folder read-write. The media mount may be read-only. See [the Plex config folder check](guides/previews-readiness.md#plex-config-folder).
- Emby previews: the container needs write access to the media, because the preview file is saved next to each video.
- Jellyfin previews: the default is next to each video as well. [Off-media mode](guides/previews-readiness.md#jellyfin-config-folder) needs a writable Jellyfin config mount and the Media Preview Bridge plugin, and then the media may stay read-only.
- Plex Intro & Credits and chapter thumbnails: run a [Plex database node](remote-nodes.md) beside Plex.
- Plex loudness: needs Plex 1.43.4 or newer and database access, either local or through a Plex database node (version 1.2.2 or newer). A database on a network share is not supported. See [Plex loudness requirements](plex-loudness-normalization.md).
- Plex voice activity: Plex only. Emby and Jellyfin have no voice activity or subtitle auto-sync, so this app does nothing for them. It needs database access, local or through a Plex database node (version 1.3.0 or newer). See [Plex voice activity](plex-subtitle-auto-sync.md).

Start with one file and compare the worker's activity with each server's result. A network share or a slow disk can limit speed even when the GPU is idle.

![Servers page with one card each for Plex, Jellyfin and Emby. Each card shows a status dot, an on/off switch, the server URL, how many libraries are enabled, and Edit, Refresh libraries and Delete buttons. An Add server tile sits below.](images/tour-resolve.webp)

The webhook URL for Sonarr, Radarr and the media servers is in **Automation → Triggers**. A Plex server's own webhook is under **Servers → Edit → Webhook & Scanner**.

## Output formats per server
<a id="per-vendor-output-formats"></a>

| Server | What is written | Where |
|---|---|---|
| Plex | BIF bundle | In the Plex config folder: `Media/localhost/{hash}/.../index-sd.bif` |
| Emby | BIF file | Next to the video: `{basename}-{width}-{interval}.bif` |
| Jellyfin | Trickplay images (JPG sheets of 10×10 thumbnails) | Next to the video: `{basename}.trickplay/{width} - 10x10/{0,1,…}.jpg`, or, in off-media mode, in Jellyfin's data folder at `<config>/data/trickplay/<first two characters of the item id>/<item id>/<width> - 10x10/` |

Emby and default-layout Jellyfin write next to the video, so this container needs the media mounted `:rw` for them. A `:ro` mount makes each write fail with "Read-only file system". Plex writes only into its config folder. See [Volume mounts](getting-started.md#volume-mounts).

### Jellyfin off-media mode

Turn on **Store trickplay off the media drive** (**Servers → Edit → Connection** for your Jellyfin server) to keep previews off the media drive. Previews already written next to the media stay where they are until you delete them. The mode needs the Media Preview Bridge plugin, Jellyfin's config folder mounted read-write in this container, and Jellyfin's **Save trickplay images next to media** turned off. [Setup Health](guides/previews-readiness.md#jellyfin-config-folder) checks each of these.

### Jellyfin library settings

Jellyfin reads this app's previews only when each library has **Enable trickplay image extraction** on, and its **Save trickplay images next to media** matches the layout the app writes. Setup Health shows the value each setting should have and can change it. See [Library settings](guides/previews-readiness.md#library-settings).

### Media Preview Bridge plugin

The **Media Preview Bridge** plugin makes new Jellyfin previews appear at once. Install it with one click from the **Setup Health** tab. Without it, previews appear after Jellyfin's next library scan, so keep Jellyfin's scan-time extraction on (see [Jellyfin scan-time extraction](guides/previews-readiness.md#scan-extraction)). More in the [plugin README](https://github.com/stevezau/media_preview_generator/blob/dev/jellyfin-plugin/README.md).

To install the plugin by hand, add this URL in Jellyfin under **Dashboard → Plugins → Repositories**, install **Media Preview Bridge** from the Catalogue and restart Jellyfin. Updates then arrive through Jellyfin's normal plugin updates.

```text
https://mediapreviewgenerator.dev/jellyfin-plugin/manifest.json
```

## Plex generation without waiting for Plex

The app writes a Plex preview straight from the media file. It does not need Plex to know the file yet. Start it from **Process a file or folder** or from a webhook that carries a file path. The server, its enabled libraries, the path mappings and a writable Plex config folder must already be set up. Title searches, library listings and webhooks that carry only a Plex item ID still need Plex to answer.

Plex may not show a new preview until it has scanned or analysed the file. The app asks Plex to do that after writing, and a later job asks again if Plex still isn't showing the preview. If Plex is offline, the preview stays written and shows up after Plex's next scan.

> [!WARNING]
> Plex's **Clean Bundles** task can delete previews for files Plex has not indexed yet. If several Plex servers share one `Media` folder, check each server's libraries before you run it.

## Webhook setup per server
<a id="webhook-configuration-per-vendor"></a>

Set the same URL in every server's webhook settings:

```text
https://<this-app>/api/webhooks/incoming?token=<webhook_secret>
```

Plex has no way to send a header, so the `token` query parameter is required there. Other servers can send an `X-Auth-Token` header instead. Emby before 4.9 has no **Request Headers** option, so add `?token=<webhook_secret>` to its URL.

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

Paste the URL above and tick **New Media Added** under **Events**. Webhooks are built into Emby, so there is no plugin to install.

To check an Emby or Jellyfin webhook, open **Servers → Edit → Webhook & Scanner**. The card says **Working** once a webhook from that server arrives (Emby's **Test** button counts), or **Rejected** with the reason, such as a wrong secret. A wrong secret shows there only when the webhook uses the URL
on that card: on the `/incoming` URL the app can't tell which server sent it.

The delay before processing, the per-server URL and the path column are covered in [Webhook integration](guides.md#webhook-integration) and [Set a delay per webhook URL](guides.md#set-a-delay-per-webhook-url).

The Jellyfin Webhook plugin's `ItemAdded` template does not include the file path, so the app asks Jellyfin for it. To skip that step, set the plugin's template body to:

```json
{
  "path": "{{Item.Path}}",
  "trigger": "file_added"
}
```

Two servers can share the same server identifier, for example cloned VMs. Then give each server its own URL: `POST /api/webhooks/server/<server_id>`.

## Library ownership and retry semantics

What happens when a webhook arrives for a file:

| Situation | Result |
|---|---|
| The path is in no enabled library of this server | The server is skipped for that file. Untick **Previews** for a library in **Servers → Edit → Libraries** and its files are skipped the same way. |
| The path is in an enabled library, but the server hasn't scanned the file yet | Plex and Emby previews are written from the local file. Output that needs the server's item ID waits for the retry queue below. |
| The server is unreachable | Plex and Emby previews can still be written. Anything that needs the server fails or waits for a later scan. |

One server failing does not stop the others. If Jellyfin's write fails, the Emby preview is still saved. The job log shows a result for each server. A server whose preview folder is missing or not mounted fails only its own previews.

## Smart dedup: skipping work that's already done

A file is not processed twice, in two ways.

**Frame cache.** When a second webhook arrives soon after the first for the same file (for example Sonarr and Plex both notify), the second reuses the frames already extracted. The cache holds recent files for 1 hour by default. A replaced file does not reuse the old frames. Several webhooks for one file at once share a single FFmpeg pass.

**Existing previews.** On a later job the app skips extraction when the preview already exists and the source file has not changed.

- Plex needs no companion file. It stores each preview under a name made from the video's content, so a preview that exists was made from that content. A replaced file gets its own new preview and the old one stays. If Plex isn't showing the preview yet, the app asks Plex to analyze the file.
- Emby and Jellyfin outputs get a small `<file>.bif.meta` file that records the source file's size and last-modified time. If every output exists and the source is unchanged, extraction is skipped. A preview without this file counts as current.

When the source file changes, for example a Sonarr quality upgrade, FFmpeg runs again on its own. To force it, choose **Regenerate all** when you start a job.

> [!WARNING]
> Plex remembers where each preview image sits in the file the first time someone views it. After **Regenerate all** replaces a Plex preview that someone has viewed since Plex last started, Plex shows broken preview images for that video until you restart Plex. The job log warns when this can happen.

A preview is written to a temporary file first and swapped in when it is complete, so a failed write leaves the previous preview in place.

## Slow-backoff retry queue

When a server hasn't indexed a file yet, the app retries later instead of waiting for you to run the job again. This covers output that needs the server's item ID, files no server knows yet, stale paths, and Emby or Jellyfin previews waiting for the server to register the item. Plex previews don't use it, because they don't depend on Plex having indexed the file.

The wait before each retry is 1, 2, 5, 15 and then 60 minutes. The default five retries take about 83 minutes in total. Two settings under **Settings → Processing options → Retry policy** change this:

- **Retry count** (default 5, up to 10). Retries after the fifth wait 60 minutes each.
- **Initial retry delay** (default 30 s, range 10 to 300 s). The schedule scales with it: 60 doubles every wait, and 15 or less halves it (30 s, 1 min, 2.5 min and so on).

Each retry is its own "Retry" job that covers only the files still pending. On the Dashboard's Jobs queue a waiting retry shows a **Retry n/N** badge and a countdown such as "Retry starting in 2 min". A retry skips work that already succeeded through another path, for example Plex's own webhook arriving after its scan.

![The Jobs queue with four rows: Tears of Steel running at 62%, Sintel pending with Retry 2/5 and Retry starting in 4 min, Big Buck Bunny completed, and Elephants Dream pending](images/tour-retry.webp)

## Setup Health<a id="previews-readiness--the-unified-is-everything-set-up-right-panel"></a>

Setup Health checks each server's settings and fixes the ones that stop previews showing up. Open **Servers**, and click the red **must fix** or amber **recommended** pill next to a server's name. The server's **Edit** dialog opens on the **Setup Health** tab. Each check there has an ⓘ explanation, and a button to fix it where the app can. The [Setup Health guide](guides/previews-readiness.md) describes the checks.

Turning off Jellyfin's trickplay extraction deletes every preview this app has written, so the app asks you to type `disable trickplay` first. See [Trickplay enabled in Jellyfin](guides/previews-readiness.md#enable-trickplay).

## Inspector (multi-server)

**Tools → Inspector** shows a published preview frame by frame, and the file's intro and credits on each server. One search covers every server, or the one you pick, and merges a film that several servers have into one row. See [Inspector](guides.md#inspector).
