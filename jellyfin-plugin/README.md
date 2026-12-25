# Media Preview Bridge for Jellyfin

Lets [Media Preview Generator](https://github.com/stevezau/media_preview_generator) register the trickplay it wrote, so the previews appear in the player without Jellyfin running its own FFmpeg pass. It also lets the app push Skip Intro and Skip Credits markers, which Jellyfin serves as media segments. Any tool that writes Jellyfin's trickplay tile format to disk, or knows where an intro starts and ends, can use the API below.

## Install

Needs Jellyfin 10.11 or 12.0.

1. In Jellyfin, go to Dashboard → Plugins → Repositories and click **+**. Add `https://mediapreviewgenerator.dev/jellyfin-plugin/manifest.json`.
2. Go to Catalog and install **Media Preview Bridge**.
3. Restart Jellyfin.

## Why it exists

Jellyfin registers new trickplay only through the per-library "Extract trickplay images during the library scan" setting. If you turn that off because an external tool makes the previews, Jellyfin doesn't see the previews on disk and the player can't show them. This plugin gives the tool an HTTP endpoint that registers them with Jellyfin directly.

Jellyfin's `/MediaSegments` endpoint is read-only, and it serves only segments from a registered segment provider. This plugin stores the markers you push and registers a segment provider named **Media Preview Bridge** that hands them to Jellyfin. The markers show up straight away and survive library scans, metadata refreshes, restarts and the Media Segment Scan task.

## API

| Endpoint | Auth | What it does |
|---|---|---|
| `GET /MediaPreviewBridge/Ping` | anonymous | Returns `{plugin, version, ok:true, trickplayRoot, features}`. Use `ok` to detect whether the plugin is installed. `trickplayRoot` is Jellyfin's data-folder trickplay directory relative to the config root (for example `data/trickplay`), for off-media publishing. `features` lists what this build supports (`["trickplay", "markers", "refresh-if-changed"]`). |
| `GET /MediaPreviewBridge/ResolvePath?path=/media/Show/S01E01.mkv` | admin | Finds the item whose file is at `path` (as Jellyfin sees it, matched exactly) with one indexed lookup, so file names with brackets or tags like `HDR` resolve where Jellyfin's title search fails. On Jellyfin 12 it also finds a merged alternate version's file. Returns `{itemId, name, type}`; 400 if `path` is missing, 404 if no item has that path. |
| `POST /MediaPreviewBridge/Trickplay/{itemId}?width=320&intervalMs=10000&saveWithMedia=true` | admin | Looks in the trickplay folder Jellyfin expects for this item (asked from Jellyfin itself), counts the thumbnails and registers the trickplay row with Jellyfin. `intervalMs` is the time between two thumbnails. The count uses it together with the item's length. Returns 204 on success, 404 if the item or trickplay folder isn't found. |
| `POST /MediaPreviewBridge/RefreshIfChanged/{itemId}` | admin | If the item's file changed since Jellyfin last read it, refreshes the item and answers when the refresh is done. Jellyfin deletes an item's trickplay on its first refresh after the file changes, so call this before writing new trickplay for the file. Returns `{refreshed}`; 404 if the item doesn't exist. |
| `GET /MediaPreviewBridge/Markers/{itemId}` | admin | The markers stored for the item: `{itemId, fileSize, stale, segments: [{type, startTicks, endTicks}]}`. `fileSize` is left out when none was stored. `stale` is `true` when the stored `fileSize` differs from the file on disk, and those markers aren't served. 404 if the item doesn't exist. |
| `POST /MediaPreviewBridge/Markers/{itemId}` | admin | Replaces the item's markers and publishes them straight away. Body `{segments, fileSize?}`. Returns `{itemId, stored}`. Answers 400 for missing `segments`, more than 64 segments, an unsupported type, `endTicks <= startTicks`, a negative start, `fileSize <= 0` or a non-video item, and 404 if the item doesn't exist. |
| `DELETE /MediaPreviewBridge/Markers/{itemId}` | admin | Removes the item's markers (only the ones this plugin published). Returns 204; 404 if the item doesn't exist. |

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

- `type` is `Intro`, `Outro` (credits), `Recap` or `Preview`, in any letter case. Numbers are rejected. Times are ticks (1 ms = 10,000 ticks). At most 64 segments.
- `segments` is required. Each POST replaces everything stored for the item. `{"segments": []}` clears it, the same as `DELETE`. A body without `segments` is rejected.
- `fileSize` (optional, bytes) is the size of the media file the markers were detected on. While the file on disk has a different size (it was replaced), the markers aren't served and `GET` reports `stale: true`. Push markers for the new file to fix that. Without `fileSize`, or when the file can't be read, the markers are always served.
- Errors are `{"error": "…"}` with status 400. A body that isn't valid JSON for this shape (for example ticks as text) gets ASP.NET's standard 400 validation response, and a `Content-Type` that isn't JSON gets 415.
- Only the plugin's own segments change. Segments from other providers (chapter-based, Intro Skipper) stay.
- Markers are stored as one small JSON file per item in `<jellyfin-config>/plugins/Jellyfin.Plugin.MediaPreviewBridge/markers/`. A file that can't be read or doesn't hold valid markers is ignored (logged as a warning) and counts as no markers. The next POST replaces it.
- If the provider is switched off for a library (Library → Media Segment Providers), Jellyfin keeps the markers but doesn't serve them.
- On Jellyfin 12, a refresh that finds the media file changed deletes the item's stored markers along with its other extracted data. Push them again for the new file.
- On Jellyfin 10.11, replaced-file markers are held back only by the `fileSize` check, so send `fileSize` with every POST.
- When Jellyfin removes a video from the library, its stored markers are deleted too. Jellyfin 10.11 reports only the top item when a whole show or season folder is removed, so the scheduled task **Media Preview Bridge: clean up Intro & Credits markers** (Dashboard → Scheduled Tasks → Maintenance, after every start and daily at 03:00) deletes the stored markers of items Jellyfin no longer has. It waits up to 10 minutes while Jellyfin is starting or a library scan is running, and skips the run if that doesn't end. This stops a cold start from deleting every item's markers.
- The segment provider takes part only once markers have been pushed (the `markers` folder exists), so servers that only use trickplay do no extra work.

## Required Jellyfin library options

Set these on each library whose trickplay comes from this plugin. Setup Health in Media Preview Generator sets them for you.

| Option | Value | Why |
|---|---|---|
| `EnableTrickplayImageExtraction` | `true` | Must be on. When it is off, Jellyfin deletes trickplay directories on the next refresh. |
| `ExtractTrickplayImagesDuringLibraryScan` | `false` | Stops Jellyfin running FFmpeg for each item during library scans. |
| `SaveTrickplayWithMedia` | `true` (next to the media) or `false` (Jellyfin's data folder) | Must match the layout the tool writes. `true` reads `<media_dir>/<basename>.trickplay/`. `false` reads `<config>/data/trickplay/` and keeps the media drive clean (use it with `saveWithMedia=false`). |

## Compatibility

- Jellyfin 10.11.x: build `10.11.x.y`, .NET 9, compiled against `Jellyfin.Controller` 10.11.0.
- Jellyfin 12.0.x: build `12.0.x.y`, .NET 10, compiled against `Jellyfin.Controller` 12.0.0. Jellyfin 12 segment providers need a method the 10.11 build lacks, so the 10.11 build can't serve markers there.

The catalog lists both builds with their `targetAbi`, and Jellyfin installs the one that matches the server. The plugin has no settings page.

To build it yourself, see [CONTRIBUTING.md](../CONTRIBUTING.md#building-the-jellyfin-plugin-locally). `<jellyfin-config>` is wherever Jellyfin stores its config:

- Docker: your mapped `/config` volume (for example `/mnt/user/appdata/jellyfin/config` on Unraid).
- Linux package install: usually `/var/lib/jellyfin/`.
- Windows: `%ProgramData%\Jellyfin\Server\`.
- macOS: `~/.config/jellyfin/`.
