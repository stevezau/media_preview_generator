# Media Preview Bridge for Emby

Lets [Media Preview Generator](https://github.com/stevezau/media_preview_generator) show Skip Intro and Skip Credits in Emby, and keeps those markers when Emby refreshes an item's metadata.

Emby has no API for writing intro or credits markers, so this plugin adds one. Emby stores markers as chapter rows of type `IntroStart`, `IntroEnd`, `CreditsStart` and (on supported servers) `CreditsEnd`, and `POST /Items/{id}` ignores chapters. It writes the markers next to the file's own chapters, which it never changes, and it removes only the markers it wrote. Markers from Emby's own intro detection or from other plugins stay unless you ask for this app's markers to replace them.

Emby's "Replace all metadata" and "Search for missing metadata" refreshes delete every marker. The plugin keeps a copy of what it was sent and writes the markers back during that refresh, as long as the file on disk is still the one the markers were detected on. Normal refreshes, library scans and restarts don't touch the markers.

## Install

Pick the build for your Emby version: the 4.9, 4.10 and 4.11 builds aren't interchangeable.

1. Download `MediaPreviewBridge.Emby-4.11.dll` (Emby 4.11), `MediaPreviewBridge.Emby-4.10.dll` (Emby 4.10) or `MediaPreviewBridge.Emby-4.9.dll` (Emby 4.9) from the plugin's GitHub release (tags `emby-plugin-v…`) and rename it to `MediaPreviewBridge.Emby.dll`.
2. Copy it into Emby's `plugins` folder (`/config/plugins` in the official container).
3. Restart Emby.

After the restart, the **Intro & Credits** tab in Media Preview Generator shows the plugin as ready for that Emby server. If Emby's plugin catalog lists the plugin, that tab's **Install** button installs it and restarts Emby.

The Bridge advertises `credits_end` only on Emby 4.11.0.14 or newer when the running server's marker enum contains `CreditsEnd`. Older servers continue to use start-only credits. The existing marker store remains readable; publishing existing MPG decisions again can add the credits end without rerunning OCR.

## Uninstall

1. Clear the markers first: call `DELETE /MediaPreviewBridge/Markers/{Id}` for each item. Media Preview Generator can't clear a whole server, and turning Intro & Credits off leaves the markers in place.
2. Delete `MediaPreviewBridge.Emby.dll` and the `MediaPreviewBridge.Emby` folder from Emby's `plugins` folder, then restart Emby.

If you skip step 1, the markers stay in Emby with nothing to remove them or put them back. Only a "Replace all metadata" refresh of the item removes them, and it also removes every other marker.

## API

Every JSON field is PascalCase, and Emby leaves out fields that are null (treat a missing field as null). Times are ticks (1 ms = 10,000 ticks). `{Id}` is Emby's numeric item id.

| Endpoint | Auth | What it does |
|---|---|---|
| `GET /MediaPreviewBridge/Ping` | anonymous | `{"Ok": true, "Version": "<plugin version>", "Features": ["markers"]}`, with `"credits_end"` added to `Features` on supported Emby servers. Use `Ok` to detect that the plugin is installed. |
| `GET /MediaPreviewBridge/Markers/{Id}` | admin | The item's stored markers as a `MarkersResponse` (`Stored` is 0). |
| `POST /MediaPreviewBridge/Markers/{Id}` | admin | Replaces the item's stored markers and writes them into Emby's chapters straight away. Returns a `MarkersResponse`; `Stored` is the number of marker rows from this plugin the item now shows. |
| `DELETE /MediaPreviewBridge/Markers/{Id}` | admin | Removes the rows the plugin wrote for the item and its stored markers. Returns a `MarkersResponse` with `Stored` 0. With nothing stored, no row changes. |

POST body:

```json
{"IntroStartTicks": 100000000, "IntroEndTicks": 400000000, "CreditsStartTicks": 1000000000, "FileSize": 6421799,
 "ReplaceOwn": false}
```

`MarkersResponse`:

```json
{"Id": "1234", "Found": true, "IntroStartTicks": 100000000, "IntroEndTicks": 400000000,
 "CreditsStartTicks": 1000000000, "FileSize": 6421799, "Stale": false, "Stored": 3}
```

### Reference

- Answers are HTTP 200 JSON, so every supported Emby version answers the same way. An unknown or non-numeric id gives `Found: false, Error: "item not found"`. A body the plugin refuses gives `Found: true` with `Error` saying why, and nothing is stored. Emby answers 401 without a token and 403 for a user who isn't an administrator.
- When the store file or the item's chapters can't be written, the answer is HTTP 500 with the same JSON shape and `Error` set. The store and the chapter rows stay as they were. If Emby stops in the middle of a write (a restart, a crash), the next POST, DELETE or update of the item finishes it.
- Intro (start and end) and credits are two types. `ReplaceOwn` (default `false`) decides what happens when the item already has rows of a type that the plugin didn't write (Emby's own intro detection, another plugin). `false` keeps those rows and adds none of its own for that type. `true` replaces them with its own. The plugin's own earlier rows are always replaced. A skipped type is added at the item's next update if it has no rows by then.
- Intro start and end come together or not at all, with `0 <= IntroStartTicks < IntroEndTicks`. `CreditsStartTicks` is `>= 0`. On a server advertising `credits_end`, the optional `CreditsEndTicks` must be greater than `CreditsStartTicks`. Older servers use only the start. At least one of intro or credits is required: use `DELETE` to clear.
- `FileSize` (optional, bytes) is the size of the file the markers were detected on. The plugin also stores the item's path. While the file on disk has a different size or the item has a different path (the file was replaced), the markers are stored but not shown, `Stale` is `true`, nothing is written back, and the plugin's rows are removed at the item's next update. Push markers for the new file to fix that. Without `FileSize`, or when the file can't be read, only the path is compared.
- `Replacing*Ticks` (`ReplacingIntroStartTicks`, `ReplacingIntroEndTicks`, `ReplacingCreditsStartTicks`, `ReplacingCreditsEndTicks`) appear only while a write is under way, or after Emby stopped in the middle of one. They hold the plugin's markers that the item's rows showed before it. A caller that asks which rows are the plugin's own has to count them too. They go at the next POST, DELETE or item update.
- With Emby Premiere's intro detection on for the library, Emby may detect an episode again after the plugin wrote its markers, and Emby's save replaces all of the item's marker rows. The plugin's rows (including `CreditsStart`) can disappear until the item's next update. Media Preview Generator's read-back check sends them again.
- The file's own chapters (`MarkerType: Chapter`) are kept on every write.
- Markers are stored as one JSON file per item in `<emby-config>/plugins/MediaPreviewBridge.Emby/markers/`. The folder is logged at start-up as "Media Preview Bridge: marker store …". A file that can't be read or doesn't hold valid markers counts as no markers, is logged once and is never written back. The next POST replaces it.
- When Emby removes a video from the library, its stored markers are deleted. When a whole show folder is removed, Emby reports only the show, so the scheduled task **Media Preview Bridge: clean up Intro & Credits markers** (Scheduled Tasks → Maintenance, after every start and daily at 03:00) deletes the stored markers of items Emby no longer has. It waits up to 10 minutes while Emby is starting or scanning, and skips the run if that doesn't end. Until it runs, a leftover file is only shown on an item with the same id and the same path.

## Build

```bash
dotnet build -c Release -p:EmbyAbi=4.11   # MediaBrowser.Server.Core 4.11.0.18-beta
dotnet build -c Release -p:EmbyAbi=4.10   # MediaBrowser.Server.Core 4.10.0.24-beta2
dotnet build -c Release -p:EmbyAbi=4.9    # MediaBrowser.Server.Core 4.9.1.90
```

Emby's own assemblies are compile-only references, so `MediaPreviewBridge.Emby.dll` is the only DLL in the build output.
