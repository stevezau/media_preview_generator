---
title: Setup Health
heading: Setup Health
description: What each Setup Health check means and how to fix it, so Plex, Emby and Jellyfin show the preview thumbnails
  this app generates.
---

> [Back to Guides](../guides.md) · [Configuration & API Reference](../reference.md) · [Multiple servers](../multi-server.md)

Setup Health checks the settings that decide whether your previews show up in Plex, Emby and Jellyfin. Open it from the
**Setup Health** tab of **Servers → Edit**.

| Group | What is in it |
|---|---|
| **Must fix** | A critical check is failing. |
| **Recommended** | A setting could be better. |
| **All good** | Checks that pass. |

To change a setting:

- Click **Apply recommended** on the row (some buttons say **Turn on** or similar).
- Click **Fix must-fix items** or **Fix all** to apply several. You see what will change first.
- If the row says **Change in Plex** (or Emby, Jellyfin), **Fix in this app** or **Fix on the node**, the app can't change
  it. The row says what to do.

Click **Check again** after you change something yourself.

A passing row may offer **Enable (override)** or **Disable (override)** to set the opposite value. **Dismiss** moves a
recommended row to **All good** until you click **Undismiss**.

Sections for [Intro & Credits](#intro-credits), [chapter thumbnails](#chapter-thumbnails), [loudness](#plex-loudness) and [voice activity](#plex-voice-activity) appear when the feature is on for the server.

> [!WARNING]
> Turning off Jellyfin's **Enable trickplay image extraction** makes Jellyfin delete every preview this app has written, on its next library refresh. The app asks you to type `disable trickplay` before it does this. See [Trickplay enabled in Jellyfin](#enable-trickplay).

---

## Connection  <a id="connection"></a>

Checks that the URL and credentials reach the server. A red row usually means a wrong URL, an expired credential, or a server the container can't reach.

Correct the URL or credential on the **Connection** tab of **Edit**, then click **Check again**.

---

## Server version  <a id="version"></a>

| Server | What you need |
|---|---|
| Jellyfin | 10.10 or newer |
| Plex | Any version for previews, **1.43.4 or newer** for chapter thumbnails |
| Emby | Any recent version for previews |

The **Plex version** and **Emby version** rows are for information.

---

## Chapter thumbnails  <a id="chapter-thumbnails"></a>
*Plex only. Shown when Generate chapter thumbnails is on.*

**Chapter thumbnails can be registered** (or **cannot be registered**) checks that this app can update Plex's chapter
images. It needs:

- Plex 1.43.4 or newer.
- Plex's database on the same machine as this app, or a [Plex database node](../remote-nodes.md) beside Plex. A database
  on a network share is not enough.

A failing row says why. **Choose the Plex database** opens the **Plex database** selector under **Edit → Connection**.

**Plex also generates chapter thumbnails** (or **Plex's own chapter generation is off**) reads Plex's server-wide
**Generate chapter thumbnails** setting. Set it to **Never** in **Plex Settings → Library**, so Plex doesn't make its
own. It affects all Plex libraries, and the app never changes it for you.

The two **As a scheduled task** options let Plex replace this app's images. If the app can't read the setting, the row
reads **Couldn't check Plex's chapter setting**.

Plex can still undo chapter images after you set **Never**. [Plex chapter thumbnails](../guides.md#plex-chapter-thumbnails)
explains what happens.

Turning off this app's chapter option removes these checks and keeps the images already made.

---

## Plex loudness  <a id="plex-loudness"></a>
*Plex only. Shown when this app's loudness analysis is on.*

**Loudness measurements can be stored** (or **cannot be stored**) checks that this app can write into Plex's database.

The next rows check what the job needs:

- **Libraries are chosen**: a movie or TV library is on in the **Loudness** column of the **Libraries** tab.
- **CPU workers are available**: a CPU worker group allows **Plex loudness**, with hours outside the **Pause schedule**.

**Plex also analyses loudness** (or **Plex's own loudness analysis is off**, or **…is off in this app's libraries**)
checks whether Plex repeats this app's work. The fix button is **Turn off in this app's libraries** or **Set to Never**.
[Plex loudness analysis](../plex-loudness-normalization.md#checking-the-results) explains both.

---

## Plex voice activity  <a id="plex-voice-activity"></a>
*Plex only. Shown when this app's voice activity is on.*

| Row | What it needs |
|---|---|
| **Voice activity can be stored** (or **Voice activity cannot be stored**) | Database access, described below. |
| **Libraries are chosen** | A movie or TV library on in the **Voice** column of the **Libraries** tab. |
| **CPU workers are available** | A CPU worker group that allows **Plex voice activity**, outside the **Pause schedule**. |
| **The voice activity model is in place** (or **The voice activity model is missing**) | The speech model that comes with the Docker image. |
| **Plex also makes voice activity data** | Turn off Plex's own detection, described below. |

Database access means Plex's config folder mounted on the same machine as this app, or a
[Plex database node](../remote-nodes.md) (version 1.3.0 or newer) beside Plex. The databases must belong to the
connected server.

**Configure CPU workers** opens **Settings → Workers**.

Once Plex's detection is off, the last row reads **Plex's own voice activity detection is off** (or
**…off in this app's libraries**). See
[Plex's own voice activity detection](../plex-subtitle-auto-sync.md#plexs-own-voice-activity-detection).

See [Plex voice activity](../plex-subtitle-auto-sync.md).

---

## Media Preview Bridge plugin  <a id="plugin"></a>
*Jellyfin only.*

You need the plugin for any of these:

- A library with scan-time extraction off.
- [Off-media mode](#jellyfin-config-folder).
- Intro & Credits.

| The row reads | It means |
|---|---|
| **Instant activation** | The plugin is installed. |
| **Plugin required: not installed** | You need it for one of the reasons above. |
| **Activates at the next scan or daily task** | The plugin is optional. See [how Jellyfin finds previews](#jellyfin-without-plugin). |
| **Plugin not installed** | The app couldn't read your libraries to tell whether you need it. |

**Apply recommended** adds the plugin repository to Jellyfin, installs the plugin and restarts Jellyfin (about 30
seconds).

**Disable (override)** asks you to confirm, removes the plugin and restarts Jellyfin. Previews already written stay on
disk, and Jellyfin finds them again with its daily **Generate Trickplay Images** task.

### How Jellyfin finds previews without the plugin  <a id="jellyfin-without-plugin"></a>

- With scan-time extraction on, a library scan picks up the previews of a new video.
- All other previews wait for Jellyfin's daily **Generate Trickplay Images** task (3 AM by default). That includes previews made after Jellyfin had already scanned the video.
- If that task has no schedule, those previews never appear.
- When a file is replaced under the same name, Jellyfin deletes the previews beside it at its next scan. With scan-time extraction on it makes its own.

---

## Library settings  <a id="library-settings"></a>

Per library on Jellyfin and Emby, server-wide on Plex.

### Libraries with Previews off  <a id="previews-off"></a>

A library with **Previews** off on the **Libraries** tab has no rows here and none under
[Plex's own previews](#vendor-extraction). Fixes leave it alone too. If it shares a folder with a library that has
**Previews** on, both are checked.

### Trickplay enabled in Jellyfin  <a id="enable-trickplay"></a>
*Jellyfin only, one row per library.*

This is Jellyfin's **Enable trickplay image extraction** setting on a library. Keep it **on**.

If you turn it off, Jellyfin deletes the `.trickplay/` folders this app wrote on its next library refresh. You would have
to make those previews again. To turn it off anyway, type `disable trickplay` in the confirmation.

---

### Look for trickplay next to the media file  <a id="save-trickplay-with-media"></a>
*Jellyfin only, one row per library.*

Jellyfin's **Save trickplay images next to media** setting must match the server's **Store trickplay off the media
drive**. If they don't match, Jellyfin can't see the previews.

| Store trickplay off the media drive | The row reads | Set Jellyfin's setting to |
|---|---|---|
| Off (default) | **Look for trickplay next to the media file** | **On** |
| On | **Store trickplay in Jellyfin's data folder (off the media drive)** | **Off** |

Turning it the wrong way asks you to confirm.

---

### Config folder mounted read-write and valid  <a id="jellyfin-config-folder"></a>
*Jellyfin only. Shown when the server's **Store trickplay off the media drive** is on.*

The app writes trickplay into Jellyfin's data folder instead of next to each video, so the media can be mounted
read-only. The folder is:

```text
<config>/data/trickplay/<first two characters of the item id>/<item id>/<width> - 10x10/
```

It needs all of these:

1. The **Media Preview Bridge plugin** installed in Jellyfin.
2. Jellyfin's config folder mounted read-write in this container, for example:

   ```text
   -v /path/to/jellyfin/config:/jellyfin-config
   ```

3. That path (`/jellyfin-config`) in the server's **Jellyfin config folder** field.
4. **Save trickplay images next to media** turned **off** for the libraries. Setup Health recommends this once off-media
   mode is on.

| Result | Meaning |
|---|---|
| **writable** | Good. |
| **missing** | The folder isn't mounted in this container. |
| **read-only** | It is mounted `:ro`, or PUID or PGID is wrong. |
| **wrong folder** | It isn't Jellyfin's config folder. |
| **unset** | No folder is entered. |

---

### Jellyfin scan-time extraction  <a id="scan-extraction"></a>
*Jellyfin only, one row per library.*

Jellyfin calls this **Extract trickplay images during the library scan**.

| Plugin | Setting |
|---|---|
| Installed | **Off**. The plugin registers previews itself. |
| Not installed | **On**, so a library scan [picks up new previews](#jellyfin-without-plugin). |

Turning it off without the plugin asks you to confirm.

---

### Skip Emby's chapter-image extraction  <a id="chapter-extraction"></a>
*Emby only, one row per library.*

Turn off Emby's chapter image extraction. It uses CPU, and this app doesn't use those images.

---

### Auto-detect new files (real-time monitoring)  <a id="realtime-monitor"></a>
*Emby and Jellyfin, one row per library.*

Turn it on. With it off, the server notices new files only at its next scan, so they show as "not in library yet" for
longer.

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

Turn it on. It catches changes the real-time watcher misses, for example on network mounts. Plex's default interval is
fine.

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

Checks whether Plex also makes its own previews. That wastes CPU and can overwrite this app's previews.

**Apply recommended** turns it off for that library. A library with a custom agent shows **Change in Plex** instead. In
Plex, open the library's **Edit → Advanced** and untick **Generate video preview thumbnails**.

For Jellyfin, the [scan-time extraction rows](#scan-extraction) cover this. For Emby, the [chapter-image extraction rows](#chapter-extraction) do.

---

## Plex config folder  <a id="plex-config-folder"></a>
*Plex only.*

**Plex config folder is writable** checks that the folder you entered exists in this container and is writable.

Previews are saved under `Media/localhost/<hash>/` in this folder. A `:ro` mount, a wrong path, or a PUID or PGID
mismatch stops every Plex preview from being saved. Fix the mount or the path in the server's **Edit** dialog, then
check again.

---

## Path mappings  <a id="path-mappings"></a>

The row counts your mappings (**2 path mappings configured**, say) and checks that each mapped folder exists in this
container. If one is missing, the app can't find those files and makes no previews for them. Fix it under
**Servers → Edit → Path mappings**.

---

## Intro & Credits  <a id="intro-credits"></a>

These rows appear when **Send Intro & Credits markers to this server** is on
(**Servers → Edit → Processing → Intro & Credits**). Otherwise there is one row, **Intro & Credits is off for this
server**, under **All good**.

A row whose fact couldn't be read is hidden. If the whole check fails, **Couldn't check Intro & Credits** gives the
reason. Open the card again to retry.

### Intro & Credits rows for Plex <a id="plex"></a>

| Row | What to do |
|---|---|
| **Skip buttons need Plex Pass** / **Plex Pass is active** | Get Plex Pass on the server. |
| **Plex hasn't made its marker list yet** / **Plex's marker list is ready** | Follow the steps below. |
| **Plex's library database isn't on this machine** / **…is on this machine** | Use the same machine as Plex, or a [Plex database node](../remote-nodes.md). |
| **Plex's database can't take markers** | Read the reason on the **Intro & Credits** tab. |
| **The Plex database node** rows | See the table below. |
| **TV Shows: skip buttons are hidden** / **Plex shows skip buttons in your Intro & Credits libraries** | Click **Turn on**. |
| **Plex's own detection can replace your markers** | Click **Set server-wide to Never**. |

Rows other than the last one are critical while they fail.

#### Skip buttons need Plex Pass

Without Plex Pass, Plex shows no markers and this app writes none. Viewers also need Plex Pass, or to be in your Plex
Home.

#### Make Plex's marker list

1. Turn on Plex's own intro detection for one library.
2. Play a file, then check again.
3. You can then set Plex's server-wide detection back to **Never**. Leave the library's own setting on.

#### Plex database on another machine

With a node picked, the row reads **The Plex database node isn't on the machine with Plex's database** (or **is on**),
with the badge **Fix on the node**. Give the node Plex's config folder from one of that machine's own disks.

#### Plex database node rows

These show only when a node is picked. While one is failing, no marker reaches this server.

| Row | What to do |
|---|---|
| **The Plex database node is connected** | Nothing. |
| **…isn't answering** | Markers wait and nothing is lost. |
| **…refused this app's key** | Set the same key on the node and on the **Nodes** page. |
| **…and this app are different versions** | Update the one the message names. |
| **…is beside a different Plex** | Check the node's address, or markers would go into the wrong database. |
| **…is paused** | Resume it on the **Nodes** page. |
| **This server's Plex database node isn't on the Nodes page** | Choose a node in **Edit → Connection**. |
| **…reports a new id** | Type the node's key again on its **Settings** tab on the **Nodes** page. |
| **The chosen node doesn't have its Plex database role turned on** | Start it with `NODE_ROLES=worker,plex_db`, or choose another node. |

#### Skip buttons are hidden

This is one row for each library, named after it. Each library has its own **Intro markers** and **Credits markers**
setting in Plex (**Edit library → Advanced**). Only TV libraries have the intro one.

While a setting is off, Plex hides every marker of that type in the library. **Turn on** switches it back on after you
confirm, and **Fix must-fix items** turns on all of them.

Under the last of these rows, **Set server-wide to Never** sets Plex's **Generate intro video markers** and
**Generate credits video markers** (Settings → Library) to Never for the types that are off. Skip buttons keep working.

#### Plex's own detection can replace your markers

When Plex analyses a file again, it replaces this app's markers with its own. The next Intro & Credits job puts them
back.

**Set server-wide to Never** stops this, after you confirm. It sets the two **Generate … video markers** settings for
the types Plex detects in your Intro & Credits libraries. It changes every library on the server, so **Fix all** leaves
it out.

These rows need nothing from you:

- **Plex's own detection is off**
- **…doesn't reach your Intro & Credits libraries**
- **Keeping Plex's own markers: its detection can stay on** (the server is set to "Keep Plex's")

### Jellyfin and Emby

The **Media Preview Bridge plugin** (Jellyfin) and **Media Preview Bridge for Emby plugin** (Emby) rows are critical.
Install the plugin to send markers. Previews don't need it.

The row offers **Install** where the app can do it, and Emby or Jellyfin restarts once. If Emby's plugin catalogue
doesn't list it or couldn't be read, install it by hand: **Processing → Intro & Credits** links the guide.

**The plugin is too old for intro and credits markers** (recommended): markers wait until you update the plugin.
Previews still work, and published markers are kept.

---

## Troubleshooting

| Problem | What to do |
|---|---|
| The status reads **Ready (next scan)** and you want **Ready (instant)** | Install the Media Preview Bridge plugin (Jellyfin only). |
| The status changes after a fix | Wait about 30 seconds while Jellyfin restarts. |
| A row stays after you fixed the setting | Click **Check again**. |
| A row has no Enable or Disable button | The value is already set, or the row says where to change it. |

## Related

- [Multiple servers](../multi-server.md): webhooks and per-server path mappings
- [FAQ](../faq.md)
- [Configuration & API Reference](../reference.md): the Setup Health endpoints
