---
title: Setup Health
heading: Setup Health
description: What each Setup Health check means and how to fix it, so Plex, Emby and Jellyfin show the preview thumbnails
  this app generates.
---

> [Back to Guides](../guides.md) · [Configuration & API Reference](../reference.md) · [Multiple servers](../multi-server.md)

Setup Health checks the settings that decide whether your previews show up in Plex, Emby and Jellyfin. Open it from the **Setup Health** tab of **Servers → Edit**.

Checks are grouped as:

1. **Must fix:** a critical check is failing.
2. **Recommended:** a setting could be better. **Apply recommended** (or a button such as **Turn on**) changes it. A row the app can't change shows **Change in Plex**, **Fix in this app** or **Fix on the node**, and says what to change.
3. **All good:** checks that pass.

**Fix must-fix items** and **Fix all** apply several fixes at once, after showing you what will change. A passing row may offer **Enable (override)** or **Disable (override)** to set the opposite value. **Dismiss** moves a recommended row to **All good** until you click **Undismiss**. Click **Check again** after you change something yourself.

Sections for [Intro & Credits](#intro-credits), [chapter thumbnails](#chapter-thumbnails), [loudness](#plex-loudness) and [voice activity](#plex-voice-activity) appear when the feature is on for the server.

> [!WARNING]
> Turning off Jellyfin's **Enable trickplay image extraction** makes Jellyfin delete every preview this app has written, on its next library refresh. The app asks you to type `disable trickplay` before it does this. See [Trickplay enabled in Jellyfin](#enable-trickplay).

---

## Connection  <a id="connection"></a>

Checks that the URL and credentials reach the server. A red row usually means a wrong URL, an expired credential, or a server the container can't reach.

Correct the URL or credential on the **Connection** tab of **Edit**, then click **Check again**.

---

## Server version  <a id="version"></a>

Jellyfin must be 10.10 or newer. A Plex version row (**Plex** and its number) is for information. Plex and Emby have no minimum for previews. Plex chapter thumbnails need Plex **1.43.4 or newer**.

---

## Chapter thumbnails  <a id="chapter-thumbnails"></a>
*Plex only. Shown when Generate chapter thumbnails is on.*

**Chapter thumbnails can be registered** (or **cannot be registered**) checks that this app can update Plex's chapter images. It needs Plex 1.43.4 or newer and a database this app can open safely that matches your server: a local one, or a [Plex database node](../remote-nodes.md) beside a Plex on another machine. A database on a network share is not enough. A failing row says why. **Choose the Plex database** opens the **Plex database** selector under **Edit → Connection**.

**Plex also generates chapter thumbnails** (or **Plex's own chapter generation is off**) reads Plex's server-wide **Generate chapter thumbnails** setting. Set it to **Never** in **Plex Settings → Library** so Plex doesn't make its own and this app supplies the images. It affects all Plex libraries, and the app never changes it for you. The two **As a scheduled task** options let Plex regenerate and replace the images. If the app can't read the setting, the row reads **Couldn't check Plex's chapter setting**.

**Never** doesn't stop Plex's file checks, which can still rewrite chapter image references. A later Previews job fixes them. Plex's image cache isn't cleared, so clients can show older images after regeneration. See [Plex chapter thumbnails](../guides.md#plex-chapter-thumbnails).

Turning this app's chapter option off removes these checks and keeps the images already made.

---

## Plex loudness  <a id="plex-loudness"></a>
*Plex only. Shown when this app's loudness analysis is on.*

**Loudness measurements can be stored** (or **cannot be stored**) checks that this app can write measurements into Plex's database. It also checks that a movie or TV library is on in the **Loudness** column of the server's **Libraries** tab, and that a CPU worker group allows **Plex loudness** with hours outside the Pause schedule.

**Plex also analyses loudness** (or **Plex's own loudness analysis is off**, or **…is off in this app's libraries**) checks whether Plex repeats this app's work. The fix is **Turn off in this app's libraries** when Plex has other libraries, and **Set to Never** otherwise. [Plex loudness analysis](../plex-loudness-normalization.md#checking-the-results) explains both and when they are offered.

---

## Plex voice activity  <a id="plex-voice-activity"></a>
*Plex only. Shown when this app's voice activity is on.*

Five checks:

- **Voice activity can be stored** (or **Voice activity cannot be stored**) needs Plex's config folder mounted locally on the same machine, or a [Plex database node](../remote-nodes.md) (version 1.3.0 or newer) beside a Plex on another machine, with databases that match the connected server.
- **Libraries are chosen** needs at least one movie or TV library switched on in the **Voice** column of the server's **Libraries** tab.
- **CPU workers are available** needs a CPU worker group that allows **Plex voice activity**, with hours outside the **Pause schedule**. **Configure CPU workers** opens **Settings → Workers**.
- **The voice activity model is in place** (or **The voice activity model is missing**) checks the speech model that comes with the Docker image.
- **Plex also makes voice activity data** changes to **Plex's own voice activity detection is off** (or **…off in this app's libraries**) once it is. See [Plex's own voice activity detection](../plex-subtitle-auto-sync.md#plexs-own-voice-activity-detection).

See [Plex voice activity](../plex-subtitle-auto-sync.md).

---

## Media Preview Bridge plugin  <a id="plugin"></a>
*Jellyfin only.*

The plugin is required by a library with scan-time extraction off, by [off-media mode](#jellyfin-config-folder) and by Intro & Credits. The row reads **Instant activation** (installed), **Plugin required: not installed**, or **Activates at the next scan or daily task** (optional). Without the plugin, see [how Jellyfin finds previews](#jellyfin-without-plugin).

**Apply recommended** adds the plugin repository to Jellyfin, installs the plugin and restarts Jellyfin (about 30 seconds). **Disable (override)** asks for confirmation, removes the plugin and restarts Jellyfin. Previews already written stay on disk, and Jellyfin finds them again with its daily **Generate Trickplay Images** task.

### How Jellyfin finds previews without the plugin  <a id="jellyfin-without-plugin"></a>

- With scan-time extraction on, a library scan picks up the previews of a new video.
- All other previews wait for Jellyfin's daily **Generate Trickplay Images** task (3 AM by default). That includes previews made after Jellyfin had already scanned the video.
- If that task has no schedule, those previews never appear.
- When a file is replaced under the same name, Jellyfin deletes the previews beside it at its next scan. With scan-time extraction on it makes its own.

---

## Library settings  <a id="library-settings"></a>

Per library on Jellyfin and Emby, server-wide on Plex.

### Trickplay enabled in Jellyfin  <a id="enable-trickplay"></a>
*Jellyfin only, one row per library.*

This is Jellyfin's **Enable trickplay image extraction** setting on a library. It must be **on**. Turned off, Jellyfin deletes the `.trickplay/` folders this app wrote, on its next library refresh. To turn it off anyway, type `disable trickplay` in the confirmation. Don't click through it: you would have to make the previews again to get them back.

---

### Look for trickplay next to the media file  <a id="save-trickplay-with-media"></a>
*Jellyfin only, one row per library.*

Jellyfin's **Save trickplay images next to media** setting must match the server's **Store trickplay off the media drive**:

- Off (the default): the row reads **Look for trickplay next to the media file**. Turn the setting **on**.
- On: the row reads **Store trickplay in Jellyfin's data folder (off the media drive)**. Turn the setting **off**.

If they don't match, Jellyfin can't see the previews. Turning it off asks you to confirm.

---

### Config folder mounted read-write and valid  <a id="jellyfin-config-folder"></a>
*Jellyfin only. Shown when the server's **Store trickplay off the media drive** is on.*

The app writes trickplay into Jellyfin's data folder (`<config>/data/trickplay/<first two characters of the item id>/<item id>/<width> - 10x10/`) instead of next to each video. The media can then be mounted read-only.

It needs all of these:

1. The **Media Preview Bridge plugin** installed in Jellyfin.
2. Jellyfin's config folder mounted read-write in this container, with the **Jellyfin config folder** field of the server pointing at it. Add a mount such as `-v /path/to/jellyfin/config:/jellyfin-config` (not `:ro`), and enter `/jellyfin-config` in the field.
3. **Save trickplay images next to media** turned **off** for the libraries. Setup Health recommends this once off-media mode is on.

The check reports **writable** (good), **missing** (not mounted in this container), **read-only** (mounted `:ro`, or the wrong PUID or PGID) or **unset** (no folder entered).

---

### Jellyfin scan-time extraction  <a id="scan-extraction"></a>
*Jellyfin only, one row per library.*

Jellyfin calls this **Extract trickplay images during the library scan**:

- **With the plugin:** turn it **off**. The plugin registers previews itself.
- **Without the plugin:** keep it **on**, so a library scan picks up the previews of a new video. See [how Jellyfin finds previews without the plugin](#jellyfin-without-plugin).

Turning it off without the plugin asks you to confirm.

---

### Skip Emby's chapter-image extraction  <a id="chapter-extraction"></a>
*Emby only, one row per library.*

Turn off Emby's chapter image extraction: it wastes CPU and doesn't affect anything this app publishes.

---

### Auto-detect new files (real-time monitoring)  <a id="realtime-monitor"></a>
*Emby and Jellyfin, one row per library.*

With it off, new files are noticed only on a manual scan or webhook, so they show as "not in library yet" for longer. Turn it on.

---

### Scan my library automatically  <a id="fsevent-updates"></a>
*Plex only. Server-wide.*

A setting under **Plex Settings → Library**. With it off, Plex finds new files only through this app's scan requests and its periodic scan. Turn it on.

---

### Run a partial scan when changes are detected  <a id="fsevent-partial"></a>
*Plex only. Server-wide.*

With this on, Plex re-scans only the folder that changed. With it off, one added file can start a full library scan that takes minutes. Turn it on.

---

### Scan my library periodically (safety net)  <a id="scheduled-scan"></a>
*Plex only. Server-wide.*

Catches changes the real-time watcher misses, for example on network mounts. The default interval of 12 hours is fine. Turn it on.

---

### New previews only show in Plex after its maintenance window  <a id="maintenance-window"></a>
*Plex only. Server-wide.*

Shown when Plex jobs set to run as a scheduled task make this app hold new previews until the maintenance window. **Run them when media is added** (or **Apply these Plex settings**) changes those Plex settings after you confirm, and **Dismiss** keeps them as they are. See [the notice in the guides](../guides.md#library-health).

---

## Jellyfin's daily 'Generate Trickplay Images' task  <a id="scheduled-trickplay"></a>
*Jellyfin only. Emby needs no task: it finds this app's BIF files next to the video.*

Jellyfin's daily **Generate Trickplay Images** task (3 AM by default) registers previews it finds on disk.

- **With the plugin:** disabling it is recommended. You can still run it by hand in Jellyfin's **Dashboard → Scheduled Tasks**.
- **Without the plugin:** keep it enabled, with a schedule. See [how Jellyfin finds previews without the plugin](#jellyfin-without-plugin).

---

## Tile settings match this app  <a id="trickplay-options"></a>
*Jellyfin only.*

Jellyfin's server-wide trickplay options (tile width, tile height, interval and resolution widths) must match what this app writes, or previews render wrongly. **Apply recommended** sets tile width, tile height and interval, and adds this app's width to the front of the resolution widths if missing.

---

## Plex's own previews  <a id="vendor-extraction"></a>
*Plex only, one row per library, named **library: Plex's own previews**.*

Checks whether Plex also makes its own previews, which wastes CPU and can overwrite this app's. **Apply recommended** turns it off for that library. A library with a custom agent shows **Change in Plex**: in Plex, open the library's **Edit → Advanced** and untick **Generate video preview thumbnails**.

For Jellyfin, the [scan-time extraction rows](#scan-extraction) cover this. For Emby, the [chapter-image extraction rows](#chapter-extraction) do.

---

## Plex config folder  <a id="plex-config-folder"></a>
*Plex only.*

**Plex config folder is writable** checks that the folder you entered exists in this container and is writable.

Previews are saved under `Media/localhost/<hash>/` in this folder. A `:ro` mount, a wrong path, or a PUID or PGID mismatch stops every Plex preview from being saved, without an error. Correct the mount or the path on the server's **Edit** dialog and recheck.

---

## Path mappings  <a id="path-mappings"></a>

The row counts your mappings (**2 path mappings configured**, say) and checks that every mapped folder exists in this container. If one is missing, the mapping does nothing, scan requests go out with the wrong paths and previews fail without an error. Fix it under **Servers → Edit → Path mappings**.

---

## Intro & Credits  <a id="intro-credits"></a>

These rows appear when **Send Intro & Credits markers to this server** is on (**Servers → Edit → Processing → Intro & Credits**). Otherwise there is one row, **Intro & Credits is off for this server**, under **All good**. A row whose fact couldn't be read is hidden. If the whole check fails, one row, **Couldn't check Intro & Credits** (recommended), gives the reason. Open the card again to retry.

Plex's library-setting and detection rows have buttons (**Turn on**, **Set server-wide to Never**).

### Plex

| Row | What to do |
|---|---|
| **Skip buttons need Plex Pass** (critical) / **Plex Pass is active** | Without Plex Pass, Plex shows no markers and this app writes none. Get Plex Pass on the server. Viewers need Plex Pass or to be in your Plex Home. |
| **Plex hasn't made its marker list yet** (critical) / **Plex's marker list is ready** | Turn on Plex's own intro detection for one library, play a file, then check again. After that you can set Plex's server-wide detection back to Never. Leave the library's own setting on. |
| **Plex's library database isn't on this machine** (critical) / **…is on this machine** | Run this app on the Plex machine, or run the [Plex database node](../remote-nodes.md) next to Plex. With a node picked, the row reads **The Plex database node isn't on the machine with Plex's database**, with the badge **Fix on the node**. Give the node Plex's config folder from one of that machine's own disks. |
| **The Plex database node** (critical, shown only when a node is picked) | **…is connected** is the good state. Otherwise it reads **isn't answering** (markers wait, nothing is lost), **refused this app's key** (set the same key on the node and on the Nodes page), **and this app are different versions** (the message says which to update) or **is beside a different Plex** (check the address, or markers would go into the wrong database). While it is red no marker reaches this server, and the badge reads **Fix on the node**. A node that is turned off on the Nodes page, or no longer exists, reads **Fix in this app**. |
| **TV Shows: skip buttons are hidden** (critical, one row per library, named after it) / **Plex shows skip buttons in your Intro & Credits libraries** | Each library has its own *Intro markers* and *Credits markers* setting in Plex (**Edit library → Advanced**; only TV libraries have the intro one). While one is off, Plex hides every marker of that type in the library. **Turn on** switches it back on after you confirm, and **Fix must-fix items** turns on all of them. |
| **Plex's own detection can replace your markers** (recommended) | When Plex analyses a file again it replaces the markers on it with its own, this app's included. The next Intro & Credits job puts this app's markers back, but the file shows Plex's times until then. **Set server-wide to Never** sets Plex's *Generate intro video markers* and *Generate credits video markers* to Never for the types Plex detects in your Intro & Credits libraries, after you confirm. It changes every library on the server, so **Fix all** leaves it out. |

Under the last "skip buttons are hidden" row, **Set server-wide to Never** sets Plex's *Generate intro video markers* and *Generate credits video markers* (Settings → Library) to Never for the types that are off. Skip buttons keep working.

These need nothing from you: **Plex's own detection is off**, **…doesn't reach your Intro & Credits libraries**, and **Keeping Plex's own markers: its detection can stay on** (the server is set to "Keep Plex's").

### Jellyfin and Emby

- **Media Preview Bridge plugin** (Jellyfin) and **Media Preview Bridge for Emby plugin** (Emby), critical. Install the plugin to send markers. Previews don't need it. The row offers **Install** where the app can do it. If an Emby plugin catalogue doesn't list the plugin or couldn't be read, the row says to install it by hand, and **Processing → Intro & Credits** links the guide. Emby and Jellyfin restart once.
- **The plugin is too old for intro and credits markers** (recommended). Markers wait until you update the plugin. Previews still work, and published markers are kept.

---

## Troubleshooting

- **The status reads Ready (next scan) and you want Ready (instant):** install the Media Preview Bridge plugin (Jellyfin only).
- **The status changes after a fix:** Jellyfin is restarting, which takes about 30 seconds.
- **A Must fix or Recommended item stays after you fixed a setting:** click **Check again**.
- **A row has no Enable or Disable button:** the app can't change that setting (the row says where to change it), or the value is already set.

## Related

- [Multiple servers](../multi-server.md): webhooks and per-server path mappings
- [FAQ](../faq.md)
- [Configuration & API Reference](../reference.md): the Setup Health endpoints
