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
2. **Recommended:** the server works, but a setting could be better. **Apply recommended** changes it. A row the app can't change shows a chip such as **Change in Plex UI**, and its text says what to change and where.
3. **All good:** checks that pass.

**Fix must-fix items** and **Fix all** apply several fixes at once, after showing you what will change. A passing row has no fix button. If you want the opposite value, it shows an outline **Enable (override)** or **Disable (override)** button instead. A recommended row also has **Dismiss**, which moves it to **All good** until you click **Undismiss**. Each row has an ⓘ tooltip and a link to its section on this page.

A server with **Intro & Credits** switched on also gets an [Intro & Credits section](#intro-credits). A Plex server with **Generate chapter thumbnails** switched on gets a [Chapter thumbnails section](#chapter-thumbnails). A Plex server with this app's loudness analysis switched on gets a [Plex loudness section](#plex-loudness). A Plex server with this app's voice activity switched on gets a [Plex voice activity section](#plex-voice-activity).

> [!WARNING]
> Turning off Jellyfin's trickplay image extraction makes Jellyfin delete every preview this app has written, on its next library refresh. The app asks you to type `disable trickplay` before it does this. See [Trickplay image extraction](#enable-trickplay).

---

## Connection  <a id="connection"></a>

Checks that the URL and credentials reach the server. Every other check depends on this one. A red row usually means the URL is wrong, the credential has expired, or the container can't reach the server.

To fix it, correct the URL or credential on the **Connection** tab of **Edit**, then click the refresh icon next to the badge.

---

## Server version  <a id="version"></a>

Jellyfin must be 10.10 or newer. Older versions don't read the previews this app writes, so upgrade Jellyfin. Plex and Emby have no minimum for previews. Plex chapter thumbnails have their own version check and support Plex **1.43.4 or newer**.

---

## Chapter thumbnails  <a id="chapter-thumbnails"></a>
*Plex only. Shown when Generate chapter thumbnails is on.*

**Registration** checks that this app can update the image references on Plex's existing chapters. It needs a supported Plex version, a database this app can open safely, and a connection that matches your Plex server. A local database works directly. When Plex is on another machine, pick a [Plex database node](../remote-nodes.md) beside it. A database on a network share is not enough. If the check fails, the row gives the reason. When a different database choice can fix it, the row also shows **Choose the Plex database**, which opens the **Plex database** selector under **Edit → Connection**. You can pick a node there while Intro & Credits is off.

**Plex's own generation** reads Plex's server-wide **Generate chapter thumbnails** setting. Set it to **Never** in **Plex Settings → Library** so Plex doesn't make its own and this app supplies the images. It affects all Plex libraries, and the app never changes it for you. The two **As a scheduled task** options let Plex regenerate and replace the images.

**Never** stops Plex's automatic chapter generation but not its ordinary file checks, which can still rewrite chapter image references. A later Previews job fixes those references without decoding the images again. Plex's image cache is not cleared, so clients can keep showing older images after regeneration. See [Plex chapter thumbnails](../guides.md#plex-chapter-thumbnails).

Turning this app's chapter option off removes these checks and keeps the images already made.

---

## Plex loudness  <a id="plex-loudness"></a>
*Plex only. Shown when this app's loudness analysis is on.*

**Writer readiness** checks that this app can store loudness measurements in Plex's database. Choose the movie and TV libraries to analyse in the server's loudness settings.

**Plex's own analysis** is recommended to be **Never** for **Analyze audio tracks for loudness**. While it's on, Plex analyses the same videos on the Plex machine's CPU. Keep it on and dismiss the recommendation if you need it for music, for libraries this app doesn't analyse, or for excluded files.

**Set to Never** is available when the writer is ready and video libraries are selected. It stops Plex's own loudness analysis in every library, including music. Existing measurements stay. It is left out of **Fix all**. See [Plex loudness analysis](../plex-loudness-normalization.md).

---

## Plex voice activity  <a id="plex-voice-activity"></a>
*Plex only. Shown when this app's voice activity is on.*

Five checks:

- **Voice activity can be stored** needs Plex's config folder mounted locally on the same machine, or a [Plex database node](../remote-nodes.md) (version 1.3.0 or newer) beside a Plex on another machine, with databases that match the connected server.
- **Libraries are chosen** needs at least one movie or TV library switched on in the **Voice** column of the server's **Libraries** tab.
- **CPU workers are available** needs a CPU worker group that allows **Plex voice activity**, with hours outside the **Pause schedule**. **Configure CPU workers** opens **Settings → Workers**.
- **The voice activity model is in place** checks the speech model that comes with the Docker image.
- **Plex also makes voice activity data** turns green when Plex's own voice activity detection is off, or off in each library this app uses. See [Plex's own voice activity detection](../plex-subtitle-auto-sync.md#plexs-own-voice-activity-detection).

See [Plex voice activity](../plex-subtitle-auto-sync.md).

---

## Media Preview Bridge plugin  <a id="plugin"></a>
*Jellyfin only.*

Checks that the Media Preview Bridge plugin is installed and answering. With the plugin, new previews appear in Jellyfin at once. Without it, they appear after the next library scan or Jellyfin's daily 3 AM task.

**Apply recommended** adds the plugin repository to Jellyfin, installs the plugin and restarts Jellyfin. It takes about 30 seconds, and the card updates when the plugin is ready. **Disable (override)** asks for confirmation, removes the plugin and restarts Jellyfin. Previews already written stay on disk, and Jellyfin finds them again on its next library scan.

---

## Library settings  <a id="library-settings"></a>

Settings that control preview generation and scanning. For Jellyfin and Emby they are per library. For Plex they are server-wide.

### Trickplay image extraction  <a id="enable-trickplay"></a>
*Jellyfin only.*

This is Jellyfin's main trickplay switch for a library. It must be **on**. Turned off, Jellyfin deletes the `.trickplay/` folders this app wrote, on its next library refresh. To turn it off anyway, type `disable trickplay` in the confirmation. Don't click through it: you would have to make the previews again to get them back.

---

### Save trickplay images to media folders  <a id="save-trickplay-with-media"></a>
*Jellyfin only.*

Jellyfin must look for trickplay where this app writes it. The recommended value depends on the server's **Store trickplay off the media drive** setting:

- Off (the default): turn this **on**. Jellyfin reads `<media>.trickplay/` next to each video.
- On: turn this **off**. Jellyfin reads its own data folder, where the app writes.

If they don't match, the previews stay on disk but Jellyfin can't see them until the setting matches. Turning it off asks you to confirm.

---

### Store trickplay off the media drive  <a id="jellyfin-config-folder"></a>
*Jellyfin only. Shown when the server's **Store trickplay off the media drive** is on.*

The app writes trickplay into Jellyfin's data folder (`<config>/data/trickplay/<first two characters of the item id>/<item id>/<width> - 10x10/`) instead of next to each video, the way Plex keeps its previews. This keeps the media drive clean and works with media mounted read-only.

It needs all of these:

1. The **Media Preview Bridge plugin** installed in Jellyfin. It is the only thing that registers these previews with the right thumbnail count, so the plugin check becomes required.
2. Jellyfin's config folder mounted read-write in this container, with the **Jellyfin config folder** field of the server pointing at it. Add a mount such as `-v /path/to/jellyfin/config:/jellyfin-config` (not `:ro`), and enter `/jellyfin-config` in the field.
3. **Save trickplay images to media folders** turned **off** for the libraries. Setup Health recommends this once off-media mode is on.

The check reports **writable** (good), **missing** (the path isn't mounted in this container), **read-only** (mounted `:ro`, or the wrong PUID or PGID) or **unset** (no folder entered). It only checks permissions and doesn't write a test file.

---

### Extract trickplay images during library scan  <a id="scan-extraction"></a>
*Jellyfin and Emby.*

This is the server's own scan-time preview generation. The right value depends on the server:

- **Jellyfin with the plugin:** turn it **off**. The plugin registers previews itself, so scanning again wastes CPU.
- **Jellyfin without the plugin:** keep it **on**. It is how Jellyfin finds this app's previews on its next scan. With it off and no plugin, new previews wait for Jellyfin's daily 3 AM task.
- **Emby:** turn it **off**. Emby would repeat this app's work.

Turning it off without the plugin on Jellyfin asks you to confirm.

---

### Extract chapter images during library scan  <a id="chapter-extraction"></a>
*Emby only.*

Emby's own chapter image extraction wastes CPU when this app makes the previews. Turn it off. It doesn't affect anything this app publishes.

---

### Real-time monitor  <a id="realtime-monitor"></a>
*Emby and Jellyfin.*

This is the server's file watcher that notices new files without a manual scan. With it off, new Sonarr or Radarr imports are noticed only on the next manual scan or webhook, so files show as "not in library yet" for longer. Turn it on.

---

### FSEvent library updates  <a id="fsevent-updates"></a>
*Plex only. Server-wide.*

This is Plex's filesystem event setting under **Plex Settings → Library**, which lets Plex react to file changes. With it off, Plex finds new files only through this app's scan requests (at most one per folder per minute) and Plex's periodic scan. A common reason Plex doesn't pick up a file is here. Turn it on.

---

### FSEvent partial scan  <a id="fsevent-partial"></a>
*Plex only. Server-wide.*

With this on, Plex re-scans only the folder that changed. With it off, one added file can start a full library scan that takes minutes. Turn it on.

---

### Scheduled library updates  <a id="scheduled-scan"></a>
*Plex only. Server-wide.*

Plex's periodic scan is the fallback when the real-time watcher misses a change, for example on network mounts or after a container restart. The default interval of 12 hours is fine. Turn it on.

---

## Scheduled trickplay task  <a id="scheduled-trickplay"></a>
*Jellyfin and Emby.*

Both servers have a daily **Generate Trickplay Images** task (3 AM by default) that finds previews on disk and registers them.

- **Emby:** keep it enabled. It is the only way Emby finds the BIF files this app writes. With no triggers, previews never appear in the player. **Apply recommended** restores the default daily trigger.
- **Jellyfin with the plugin:** the task only repeats the plugin's work, so disabling it is recommended. You can still run it by hand in Jellyfin's **Dashboard → Scheduled Tasks**.
- **Jellyfin without the plugin:** keep it enabled. It is how Jellyfin finds the previews.

---

## Server trickplay options  <a id="trickplay-options"></a>
*Jellyfin only.*

Jellyfin's server-wide trickplay options (tile width, tile height, interval and resolution widths) must match the values this app writes. If they differ, previews appear to load but render wrongly. **Apply recommended** changes them to match. It sets only tile width, tile height and interval, and adds this app's width at the front of Jellyfin's list of resolution widths if it is missing. Other options are left as they are. It is safe to click again.

---

## Vendor-side preview generation  <a id="vendor-extraction"></a>

Checks whether the server is also generating its own previews on top of this app's. That wastes CPU. The setting that matters per server:

- **Plex:** **Generate video preview thumbnails**. Set it to **Never**.
- **Emby:** extraction of trickplay and chapter images during library scans, on each library.
- **Jellyfin:** extraction during library scans, which follows the same plugin rule as [Extract trickplay images during library scan](#scan-extraction). Trickplay image extraction itself stays on.

The row shows the current state, for example "stopped on 3/5 libraries", and has fix buttons. With the Jellyfin plugin missing, the row recommends leaving extraction running and offers only **Enable**.

---

## Plex config folder  <a id="plex-config-folder"></a>
*Plex only.*

Checks that the Plex config folder you entered exists in this container and is writable. The app only checks permissions and doesn't write a test file.

Previews are saved under `Media/localhost/<hash>/` in this folder. A `:ro` mount, a wrong path, or a PUID or PGID mismatch stops every Plex preview from being saved, without an error. To fix it, correct the mount or the path on the server's **Edit** dialog and recheck.

---

## Path mappings  <a id="path-mappings"></a>

Checks that every mapped folder exists in this container. If one is missing, the mapping does nothing, scan requests go out with the wrong paths and previews fail without an error. Fix it under **Servers → Edit → Path mappings**.

---

## Intro & Credits  <a id="intro-credits"></a>

These rows appear only for a server that has **Send intro & credits markers to this server** switched on (**Servers → Edit → Processing → Intro & Credits**). Until then the server shows one row, **Intro & Credits is off for this server**, under **All good**, and nothing about markers is checked. If a fact couldn't be read, its row is hidden. For example, a Plex whose database is on another machine shows nothing about Plex Pass until that is fixed.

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

- **The card says "ready (next scan)" and you want "ready (instant)":** install the Media Preview Bridge plugin (Jellyfin only).
- **The card changes state after a fix:** Jellyfin is restarting, which takes up to about 30 seconds. The card keeps checking until the server settles.
- **An "action needed" badge stays after you fixed a setting:** click the refresh icon next to the badge. The result is kept while the dialog is open.
- **A row has no Enable or Disable button:** the app can't change that setting (the row says where to change it), or the value already is the one a button would set. No button is greyed out. A button appears only when it would change something.

## Related

- [Multiple servers](../multi-server.md): webhooks and per-server path mappings
- [FAQ](../faq.md)
- [Configuration & API Reference](../reference.md): the Setup Health endpoints
