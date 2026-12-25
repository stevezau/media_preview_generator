---
title: Setup Health
heading: Setup Health
description: What each Setup Health check means and how to fix it, so Plex, Emby and Jellyfin show the preview thumbnails
  this app generates.
---

> [Back to Guides](../guides.md) · [Configuration & API Reference](../reference.md) · [Multiple servers](../multi-server.md)

Setup Health checks the settings that decide whether your previews show up in Plex, Emby and Jellyfin. Open it from the **Setup Health** tab of **Servers → Edit**.

Checks are grouped by what needs attention:

1. **Must fix:** a critical check is failing.
2. **Recommended:** the server works, but a setting could be better. **Apply recommended** changes it, and some rows name the button after what it does, such as **Turn on**. A row the app can't change shows a chip such as **Change in Plex**, **Fix in this app** or **Fix on the node**, and its text says what to change and where.
3. **All good:** checks that pass.

**Fix must-fix items** and **Fix all** apply several fixes at once, after showing you what will change. A passing row has no fix button. If you want the opposite value, it shows an outline **Enable (override)** or **Disable (override)** button instead. A recommended row also has **Dismiss**, which moves it to **All good** until you click **Undismiss**. Each row has an ⓘ that explains it. Click **Check again** after you change something yourself.

A server with **Intro & Credits** switched on also gets an [Intro & Credits section](#intro-credits). A Plex server with **Generate chapter thumbnails** switched on gets a [Chapter thumbnails section](#chapter-thumbnails). A Plex server with this app's loudness analysis switched on gets a [Plex loudness section](#plex-loudness). A Plex server with this app's voice activity switched on gets a [Plex voice activity section](#plex-voice-activity).

> [!WARNING]
> Turning off Jellyfin's **Enable trickplay image extraction** makes Jellyfin delete every preview this app has written, on its next library refresh. The app asks you to type `disable trickplay` before it does this. See [Trickplay enabled in Jellyfin](#enable-trickplay).

---

## Connection  <a id="connection"></a>

Checks that the URL and credentials reach the server. Every other check depends on this one. A red row usually means the URL is wrong, the credential has expired, or the container can't reach the server.

To fix it, correct the URL or credential on the **Connection** tab of **Edit**, then click **Check again**.

---

## Server version  <a id="version"></a>

Jellyfin must be 10.10 or newer. Older versions don't read the previews this app writes, so upgrade Jellyfin. Plex and Emby have no minimum for previews. Plex chapter thumbnails have their own version check and support Plex **1.43.4 or newer**.

---

## Chapter thumbnails  <a id="chapter-thumbnails"></a>
*Plex only. Shown when Generate chapter thumbnails is on.*

**Chapter thumbnails can be registered** (or **cannot be registered**) checks that this app can update the image references on Plex's existing chapters. It needs a supported Plex version, a database this app can open safely, and a connection that matches your Plex server. A local database works directly. When Plex is on another machine, pick a [Plex database node](../remote-nodes.md) beside it. A database on a network share is not enough. If the check fails, the row gives the reason. When a different database choice can fix it, the row also shows **Choose the Plex database**, which opens the **Plex database** selector under **Edit → Connection**. You can pick a node there while Intro & Credits is off.

**Plex also generates chapter thumbnails** (or **Plex's own chapter generation is off**) reads Plex's server-wide **Generate chapter thumbnails** setting. Set it to **Never** in **Plex Settings → Library** so Plex doesn't make its own and this app supplies the images. It affects all Plex libraries, and the app never changes it for you. The two **As a scheduled task** options let Plex regenerate and replace the images. If the app can't read the setting, the row reads **Couldn't check Plex's chapter setting**.

**Never** stops Plex's automatic chapter generation but not its ordinary file checks, which can still rewrite chapter image references. A later Previews job fixes those references without decoding the images again. Plex's image cache is not cleared, so clients can keep showing older images after regeneration. See [Plex chapter thumbnails](../guides.md#plex-chapter-thumbnails).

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

The row shows when something needs the plugin: a library with scan-time extraction off, [off-media mode](#jellyfin-config-folder), or Intro & Credits. It reads **Plugin required: not installed** until you install it. With Intro & Credits on, an installed plugin reads **Instant activation**. With the plugin, new previews appear in Jellyfin at once. Without it, see [how Jellyfin finds previews without the plugin](#jellyfin-without-plugin).

**Apply recommended** adds the plugin repository to Jellyfin, installs the plugin and restarts Jellyfin. It takes about 30 seconds. **Disable (override)** asks for confirmation, removes the plugin and restarts Jellyfin. Previews already written stay on disk. Jellyfin finds them again with its daily **Generate Trickplay Images** task.

### How Jellyfin finds previews without the plugin  <a id="jellyfin-without-plugin"></a>

- With scan-time extraction on, a library scan picks up the previews of a new or changed video.
- All other previews wait for Jellyfin's daily **Generate Trickplay Images** task (3 AM by default). That includes previews made after Jellyfin had already scanned the video.
- If that task has no schedule, those previews never appear.

---

## Library settings  <a id="library-settings"></a>

Settings that control preview generation and scanning. For Jellyfin and Emby they are per library. For Plex they are server-wide.

### Trickplay enabled in Jellyfin  <a id="enable-trickplay"></a>
*Jellyfin only, one row per library.*

This is Jellyfin's **Enable trickplay image extraction** setting on a library. It must be **on**. Turned off, Jellyfin deletes the `.trickplay/` folders this app wrote, on its next library refresh. To turn it off anyway, type `disable trickplay` in the confirmation. Don't click through it: you would have to make the previews again to get them back.

---

### Look for trickplay next to the media file  <a id="save-trickplay-with-media"></a>
*Jellyfin only, one row per library.*

This is Jellyfin's **Save trickplay images next to media** setting. Jellyfin must look for trickplay where this app writes it, so the row and its value depend on the server's **Store trickplay off the media drive** setting:

- Off (the default): the row reads **Look for trickplay next to the media file**. Turn the setting **on**. Jellyfin reads `<media>.trickplay/` next to each video.
- On: the row reads **Store trickplay in Jellyfin's data folder (off the media drive)**. Turn the setting **off**. Jellyfin reads its own data folder, where the app writes.

If they don't match, the previews stay on disk but Jellyfin can't see them until the setting matches. Turning it off asks you to confirm.

---

### Config folder mounted read-write and valid  <a id="jellyfin-config-folder"></a>
*Jellyfin only. Shown when the server's **Store trickplay off the media drive** is on.*

The app writes trickplay into Jellyfin's data folder (`<config>/data/trickplay/<first two characters of the item id>/<item id>/<width> - 10x10/`) instead of next to each video, the way Plex keeps its previews. This keeps the media drive clean and works with media mounted read-only.

It needs all of these:

1. The **Media Preview Bridge plugin** installed in Jellyfin. It is the only thing that registers these previews with the right thumbnail count, so the plugin check becomes required.
2. Jellyfin's config folder mounted read-write in this container, with the **Jellyfin config folder** field of the server pointing at it. Add a mount such as `-v /path/to/jellyfin/config:/jellyfin-config` (not `:ro`), and enter `/jellyfin-config` in the field.
3. **Save trickplay images next to media** turned **off** for the libraries. Setup Health recommends this once off-media mode is on.

The check reports **writable** (good), **missing** (the path isn't mounted in this container), **read-only** (mounted `:ro`, or the wrong PUID or PGID) or **unset** (no folder entered). It only checks permissions and doesn't write a test file.

---

### Jellyfin scan-time extraction, Skip Emby's own trickplay generation  <a id="scan-extraction"></a>
*Jellyfin and Emby, one row per library.*

This is the server's own preview generation during a library scan. Jellyfin calls the setting **Extract trickplay images during the library scan**. The right value depends on the server:

- **Jellyfin with the plugin:** turn it **off**. The plugin registers previews itself, so scanning again wastes CPU.
- **Jellyfin without the plugin:** keep it **on**, so a library scan picks up the previews of a new or changed video. See [how Jellyfin finds previews without the plugin](#jellyfin-without-plugin).
- **Emby:** turn it **off**. Emby would repeat this app's work.

Turning it off without the plugin on Jellyfin asks you to confirm.

---

### Skip Emby's chapter-image extraction  <a id="chapter-extraction"></a>
*Emby only, one row per library.*

Emby's own chapter image extraction wastes CPU when this app makes the previews. Turn it off. It doesn't affect anything this app publishes.

---

### Auto-detect new files (real-time monitoring)  <a id="realtime-monitor"></a>
*Emby and Jellyfin, one row per library.*

This is the server's file watcher that notices new files without a manual scan. With it off, new Sonarr or Radarr imports are noticed only on the next manual scan or webhook, so files show as "not in library yet" for longer. Turn it on.

---

### Scan my library automatically  <a id="fsevent-updates"></a>
*Plex only. Server-wide.*

This Plex setting under **Plex Settings → Library** lets Plex react to file changes. With it off, Plex finds new files only through this app's scan requests (at most one per folder per minute) and Plex's periodic scan. A common reason Plex doesn't pick up a file is here. Turn it on.

---

### Run a partial scan when changes are detected  <a id="fsevent-partial"></a>
*Plex only. Server-wide.*

With this on, Plex re-scans only the folder that changed. With it off, one added file can start a full library scan that takes minutes. Turn it on.

---

### Scan my library periodically (safety net)  <a id="scheduled-scan"></a>
*Plex only. Server-wide.*

Plex's periodic scan is the fallback when the real-time watcher misses a change, for example on network mounts or after a container restart. The default interval of 12 hours is fine. Turn it on.

---

### New previews only show in Plex after its maintenance window  <a id="maintenance-window"></a>
*Plex only. Server-wide.*

Shown when Plex jobs set to a scheduled task make this app hold new previews until Plex's maintenance window. **Run them when media is added** (or **Apply these Plex settings**) changes those Plex settings after you confirm, and **Dismiss** keeps them as they are. See [the notice in the guides](../guides.md#library-health).

---

## Jellyfin's or Emby's daily 'Generate Trickplay Images' task  <a id="scheduled-trickplay"></a>
*Jellyfin and Emby.*

Both servers have a daily **Generate Trickplay Images** task (3 AM by default) that finds previews on disk and registers them.

- **Emby:** keep it enabled. It is the only way Emby finds the BIF files this app writes. With no triggers, previews never appear in the player. **Apply recommended** restores the default daily trigger.
- **Jellyfin with the plugin:** the task only repeats the plugin's work, so disabling it is recommended. You can still run it by hand in Jellyfin's **Dashboard → Scheduled Tasks**.
- **Jellyfin without the plugin:** keep it enabled, with a schedule. See [how Jellyfin finds previews without the plugin](#jellyfin-without-plugin).

---

## Tile settings match this app  <a id="trickplay-options"></a>
*Jellyfin only.*

Jellyfin's server-wide trickplay options (tile width, tile height, interval and resolution widths) must match the values this app writes. If they differ, previews appear to load but render wrongly. **Apply recommended** changes them to match. It sets only tile width, tile height and interval, and adds this app's width at the front of Jellyfin's list of resolution widths if it is missing. Other options are left as they are. It is safe to click again.

---

## Plex's own previews  <a id="vendor-extraction"></a>
*Plex only, one row per library, named **library: Plex's own previews**.*

Checks whether Plex also makes its own previews, which wastes CPU and can overwrite this app's. **Apply recommended** turns it off for that library. A library with a custom agent shows **Change in Plex**: in Plex, open the library's **Edit → Advanced** and untick **Generate video preview thumbnails**.

For Emby and Jellyfin, the [scan-time extraction rows](#scan-extraction) cover this.

---

## Plex config folder  <a id="plex-config-folder"></a>
*Plex only.*

**Plex config folder is writable** checks that the Plex config folder you entered exists in this container and is writable. The app only checks permissions and doesn't write a test file.

Previews are saved under `Media/localhost/<hash>/` in this folder. A `:ro` mount, a wrong path, or a PUID or PGID mismatch stops every Plex preview from being saved, without an error. To fix it, correct the mount or the path on the server's **Edit** dialog and recheck.

---

## Path mappings  <a id="path-mappings"></a>

The row counts your mappings (**2 path mappings configured**, say) and checks that every mapped folder exists in this container. If one is missing, the mapping does nothing, scan requests go out with the wrong paths and previews fail without an error. Fix it under **Servers → Edit → Path mappings**.

---

## Intro & Credits  <a id="intro-credits"></a>

These rows appear only for a server that has **Send intro & credits markers to this server** switched on (**Servers → Edit → Processing → Intro & Credits**). Until then the server shows one row, **Intro & Credits is off for this server**, under **All good**, and nothing about markers is checked. If a fact couldn't be read, its row is hidden. For example, a Plex whose database is on another machine shows nothing about Plex Pass until that is fixed. If the check itself fails, the server shows one row, **Couldn't check Intro & Credits** (recommended), with the reason. Open the card again to check once more.

Only Plex's library-setting and detection rows have buttons (**Turn on**, **Set server-wide to Never**). Every other row says what to change and where.

### Plex

| Row | What to do |
|---|---|
| **Skip buttons need Plex Pass** (critical) / **Plex Pass is active** | Without Plex Pass, Plex shows no intro or credits markers at all, so nobody sees a skip button and this app writes nothing. Get Plex Pass on the server. Viewers need Plex Pass or to be in your Plex Home too. |
| **Plex hasn't made its marker list yet** (critical) / **Plex's marker list is ready** | Plex serves only markers attached to a database row it made itself. Turn on Plex's own intro detection for one library, play a file, then check again. After that you can set Plex's server-wide detection back to Never. Leave the library's own setting on. |
| **Plex's library database isn't on this machine** (critical) / **…is on this machine** | Markers are written into Plex's database, which is only safe from the machine the file is on. Run this app on the Plex machine, or run the [Plex database node](../remote-nodes.md) next to Plex. With a node picked, the row reads **The Plex database node isn't on the machine with Plex's database**, with the badge **Fix on the node**. Give the node Plex's config folder from one of that machine's own disks. |
| **The Plex database node** (critical, shown only when a node is picked) | **…is connected** is the good state. Otherwise it reads **isn't answering** (markers wait, nothing is lost), **refused this app's key** (set the same key on the node and on the Nodes page), **and this app are different versions** (the message says which to update) or **is beside a different Plex** (check the address, or markers would go into the wrong database). While it is red no marker reaches this server, and the badge reads **Fix on the node**. A node that is turned off on the Nodes page, or no longer exists, reads **Fix in this app**. |
| **TV Shows: skip buttons are hidden** (critical, one row per library, named after it) / **Plex shows skip buttons in your Intro & Credits libraries** | Each library has its own *Intro markers* and *Credits markers* setting in Plex (**Edit library → Advanced**; only TV libraries have the intro one). While one is off, Plex hides every marker of that type in the library, Plex's own and this app's. Until it is back on, this app also ignores Plex's own markers on that library as a second opinion. **Turn on** switches the settings back on for that library after you confirm, and **Fix must-fix items** turns on all of them after showing the list. A setting that can't be read, for example on an older Plex, shows no row. |
| **Plex's own detection can replace your markers** (recommended) | When Plex analyses a file again it replaces the markers on it with its own, this app's included. The next Intro & Credits job puts this app's markers back, but the file shows Plex's times until then. **Set server-wide to Never** sets Plex's *Generate intro video markers* and *Generate credits video markers* to Never for the types Plex detects in your Intro & Credits libraries, after you confirm. It changes every library on the server, so **Fix all** leaves it out. |

Under the last "skip buttons are hidden" row, a note offers **Set server-wide to Never**. It sets Plex's server-wide *Generate intro video markers* and *Generate credits video markers* (Settings → Library) to Never for the types that are off. That stops Plex's own detection and keeps skip buttons working. It isn't offered when Plex already never detects them, or when the server is set to "Keep Plex's".

Two more states need nothing from you. **Plex's own detection is off** or **…doesn't reach your Intro & Credits libraries**: nothing to do. **Keeping Plex's own markers: its detection can stay on**: the server is set to "Keep Plex's" under "When Plex has its own markers", so Plex's detection is what you asked for.

### Jellyfin and Emby

- **Media Preview Bridge plugin** (Jellyfin) and **Media Preview Bridge for Emby plugin** (Emby), critical. Install the plugin to send markers. Neither server has a markers API without it. Previews are not affected. The row offers **Install** where the app can do it. If an Emby plugin catalogue doesn't list the plugin or couldn't be read, the row says to install it by hand, and **Processing → Intro & Credits** links the guide. Emby and Jellyfin restart once.
- **The plugin is too old for intro and credits markers** (recommended). The installed build works for previews but not for markers, so markers wait. Update the plugin. Nothing already published is lost.

---

## Troubleshooting

- **The status reads Ready (next scan) and you want Ready (instant):** install the Media Preview Bridge plugin (Jellyfin only).
- **The status changes after a fix:** Jellyfin is restarting, which takes up to about 30 seconds. Setup Health keeps checking until the server settles.
- **A Must fix or Recommended item stays after you fixed a setting:** click **Check again**.
- **A row has no Enable or Disable button:** the app can't change that setting (the row says where to change it), or the value already is the one a button would set. No button is greyed out. A button appears only when it would change something.

## Related

- [Multiple servers](../multi-server.md): webhooks and per-server path mappings
- [FAQ](../faq.md)
- [Configuration & API Reference](../reference.md): the Setup Health endpoints
