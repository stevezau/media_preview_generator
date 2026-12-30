# Media Preview Bridge for Jellyfin

Lets [Media Preview Generator](https://github.com/stevezau/media_preview_generator) do two things in Jellyfin:

- Show the trickplay it wrote in the player, without Jellyfin running FFmpeg.
- Show Skip Intro and Skip Credits, from markers Jellyfin serves as media segments.

Other tools can use the [API](#api) below.

## Install

Needs Jellyfin 10.11 or 12.0.

1. In Jellyfin, go to **Dashboard → Plugins → Repositories** and click **+**.
2. Add this repository:

   ```text
   https://mediapreviewgenerator.dev/jellyfin-plugin/manifest.json
   ```

3. Go to **Catalog** and install **Media Preview Bridge**.
4. Restart Jellyfin.

## Why it exists

With **Extract trickplay images during the library scan** off, Jellyfin doesn't see trickplay another tool wrote. This plugin registers it.

Jellyfin's `/MediaSegments` endpoint is read-only, so the plugin adds a segment provider named **Media Preview Bridge**. Its markers show at once and survive library scans, metadata refreshes and restarts.

## API

| Endpoint | Auth | What it does |
|---|---|---|
| `GET /MediaPreviewBridge/Ping` | anonymous | Says the plugin is installed. |
| `GET /MediaPreviewBridge/ResolvePath?path=/media/Show/S01E01.mkv` | admin | Finds the item for a file path. |
| `POST /MediaPreviewBridge/Trickplay/{itemId}?width=320&intervalMs=10000&saveWithMedia=true` | admin | Registers the trickplay folder for an item. |
| `POST /MediaPreviewBridge/RefreshIfChanged/{itemId}` | admin | Refreshes an item whose file changed. |
| `GET /MediaPreviewBridge/Markers/{itemId}` | admin | Reads the item's stored markers. |
| `POST /MediaPreviewBridge/Markers/{itemId}` | admin | Replaces the item's markers and publishes them. |
| `DELETE /MediaPreviewBridge/Markers/{itemId}` | admin | Removes the markers this plugin published. |

### Ping response

Returns `{plugin, version, ok:true, trickplayRoot, features}`.

- Use `ok` to check that the plugin is installed.
- `trickplayRoot` is Jellyfin's trickplay folder relative to its config folder, for example `data/trickplay`.
- `features` lists what this build supports: `["trickplay", "markers", "refresh-if-changed"]`.

### ResolvePath response

`path` is the file path as Jellyfin sees it, matched exactly. On Jellyfin 12 it also finds a merged alternate version's file.

Returns `{itemId, name, type}`. Answers 400 if `path` is missing and 404 if no item has that path.

### Trickplay registration

Counts the thumbnails in the folder Jellyfin expects for this item and registers them. `intervalMs` is the time between two thumbnails.

Returns 204. Answers 404 if the item or its trickplay folder isn't found, and 400 for a bad `width` or `intervalMs`, a non-video item or an unreadable image.

### RefreshIfChanged response

If the file changed since Jellyfin last read it, refreshes the item and answers when the refresh is done. Returns `{refreshed}`, or 404 if the item doesn't exist.

Call this before you write new trickplay for a replaced file. Jellyfin deletes an item's trickplay on its first refresh after the file changes.

### Markers responses

- `GET` returns `{itemId, fileSize, stale, segments: [{type, startTicks, endTicks}]}`. `fileSize` is left out when none was stored.
- `stale` is `true` when the stored `fileSize` differs from the file on disk, and those markers aren't served.
- `POST` returns `{itemId, stored}`.
- `DELETE` returns 204.
- All three answer 404 if the item doesn't exist.

### `saveWithMedia` (default `true`)

Selects which layout the plugin reads. It must match where the caller wrote the previews and the library's `SaveTrickplayWithMedia` option.

- `true` puts the previews next to the media file:
  ```
  <media_dir>/<basename>.trickplay/<width> - <tileW>x<tileH>/<n>.jpg
  # e.g. /data/movies/Inception (2010)/Inception (2010).trickplay/320 - 10x10/0.jpg
  ```
- `false` puts the previews in Jellyfin's data folder, which keeps the media drive clean:
  ```
  <config>/data/trickplay/<id[..2]>/<id>/<width> - <tileW>x<tileH>/<n>.jpg
  # <id> = the item GUID in dashed lowercase form
  ```

### Markers

```
POST /MediaPreviewBridge/Markers/{itemId}
Authorization: MediaBrowser Token="<admin API key>"
Content-Type: application/json

{"fileSize": 655778272,
 "segments": [
  {"type": "Intro", "startTicks": 1268000000, "endTicks": 1570000000},
  {"type": "Outro", "startTicks": 12953240000, "endTicks": 13214720000}
]}
```

- `type` is `Intro`, `Outro` (credits), `Recap` or `Preview`, in any letter case. Numbers are rejected.
- Times are ticks (1 ms = 10,000 ticks).
- `segments` is required. Each POST replaces everything stored for the item, and `{"segments": []}` clears it like `DELETE`.
- `fileSize` (optional, bytes) is the size of the file the markers were detected on. While the file on disk has a different size, the markers aren't served.
- Without `fileSize`, or when the file can't be read, the markers are always served.

#### Marker errors

A POST answers 400 with `{"error": "…"}` for:

- Missing `segments`.
- More than 64 segments.
- An entry in `segments` that isn't an object, or has an unsupported type.
- A negative start, or `endTicks <= startTicks`.
- `fileSize <= 0`.
- A non-video item.

A body that isn't valid JSON for this shape (for example ticks as text) gets ASP.NET's standard 400 response. A `Content-Type` that isn't JSON gets 415.

#### How markers are stored

- Only the plugin's own segments change. Segments from other providers (chapter-based, Intro Skipper) stay.
- Each item has one JSON file in `<jellyfin-config>/plugins/Jellyfin.Plugin.MediaPreviewBridge/markers/`. An unreadable or invalid file is logged and counts as no markers, and the next POST replaces it.
- If the provider is switched off for a library (**Library → Media Segment Providers**), Jellyfin keeps the markers but doesn't serve them.
- Removing a video from the library deletes its stored markers.
- The scheduled task **Media Preview Bridge: clean up Intro & Credits markers** (**Dashboard → Scheduled Tasks → Maintenance**) deletes any left behind. It runs after every start and daily at 03:00.
- That task waits up to 10 minutes while Jellyfin is starting or scanning, and skips the run if that doesn't end.

#### Markers after a file is replaced

On Jellyfin 12, a refresh that finds the file changed deletes the item's stored markers with its other extracted data. Push them again for the new file.

On Jellyfin 10.11, only the `fileSize` check holds back the old markers, so send `fileSize` with every POST.

## Required Jellyfin library options

Set these on each library whose trickplay comes from this plugin. Setup Health in Media Preview Generator sets them for you.

| Option | Value |
|---|---|
| `EnableTrickplayImageExtraction` | `true` |
| `ExtractTrickplayImagesDuringLibraryScan` | `false` |
| `SaveTrickplayWithMedia` | `true` or `false`, matching `saveWithMedia` |

- With `EnableTrickplayImageExtraction` off, Jellyfin deletes trickplay folders on the next refresh.
- Turning `ExtractTrickplayImagesDuringLibraryScan` off stops Jellyfin running FFmpeg for each item during library scans.
- `SaveTrickplayWithMedia` must match [where the tool writes](#savewithmedia-default-true).

## Compatibility

| Jellyfin | Plugin build | .NET | Compiled against `Jellyfin.Controller` |
|---|---|---|---|
| 10.11.x | `10.11.x.y` | 9 | 10.11.0 |
| 12.0.x | `12.0.x.y` | 10 | 12.0.0 |

Jellyfin installs the build that matches your server. The 10.11 build can't serve markers on Jellyfin 12. The plugin has no settings page.

To build it yourself, see [CONTRIBUTING.md](../../CONTRIBUTING.md#building-the-jellyfin-plugin-locally).

`<jellyfin-config>` is wherever Jellyfin stores its config:

| Install | Folder |
|---|---|
| Docker | Your mapped `/config` volume (on Unraid, for example `/mnt/user/appdata/jellyfin/config`) |
| Linux package | Usually `/var/lib/jellyfin/` |
| Windows | `%ProgramData%\Jellyfin\Server\` |
| macOS | `~/.config/jellyfin/` |
