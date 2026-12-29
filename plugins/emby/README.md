# Media Preview Bridge for Emby

Lets [Media Preview Generator](https://github.com/stevezau/media_preview_generator) show Skip Intro and Skip Credits in Emby, and keeps those markers when Emby refreshes an item's metadata.

Emby has no API for writing intro or credits markers, so this plugin adds one. It writes them as chapter rows of type `IntroStart`, `IntroEnd`, `CreditsStart` and, on supported servers, `CreditsEnd`.

It never changes the file's own chapters and removes only the markers it wrote. Markers from Emby's own intro detection or other plugins stay unless you ask for this app's markers to replace them.

Emby's "Replace all metadata" and "Search for missing metadata" refreshes delete every marker. The plugin writes its markers back during that refresh, if the file on disk is still the one they were detected on.

## Install

Each Emby version needs its own build. They aren't interchangeable.

| Emby | File on the plugin's GitHub release (tags `emby-plugin-v…`) |
|---|---|
| 4.11 | `MediaPreviewBridge.Emby-4.11.dll` |
| 4.10 | `MediaPreviewBridge.Emby-4.10.dll` |
| 4.9 | `MediaPreviewBridge.Emby-4.9.dll` |

1. Download the file for your Emby version.
2. Rename it to `MediaPreviewBridge.Emby.dll`.
3. Copy it into Emby's `plugins` folder (`/config/plugins` in the official container).
4. Restart Emby.

The **Intro & Credits** tab in Media Preview Generator then shows the plugin as ready for that server. If Emby's plugin catalog lists the plugin, that tab's **Install** button installs it and restarts Emby.

On Emby 4.11.0.14 or newer the plugin also writes where the credits end. For markers sent before you updated the plugin, use **Check servers** in Media Preview Generator to add it.

## Uninstall

1. Clear the markers first. Call this for each item:

   ```text
   DELETE /MediaPreviewBridge/Markers/{Id}
   ```

2. Delete `MediaPreviewBridge.Emby.dll` and the `MediaPreviewBridge.Emby` folder from Emby's `plugins` folder.
3. Restart Emby.

Media Preview Generator can't clear a whole server, and turning Intro & Credits off leaves the markers in place.

> [!WARNING]
> If you skip step 1, the markers stay in Emby with nothing to remove them or put them back. Only a "Replace all metadata" refresh of the item removes them, and it also removes every other marker.

## API

Every JSON field is PascalCase. Emby leaves out fields that are null, so treat a missing field as null. Times are ticks (1 ms = 10,000 ticks). `{Id}` is Emby's numeric item id.

| Endpoint | Auth | What it does |
|---|---|---|
| `GET /MediaPreviewBridge/Ping` | anonymous | Says the plugin is installed. |
| `GET /MediaPreviewBridge/Markers/{Id}` | admin | Reads the item's stored markers. |
| `POST /MediaPreviewBridge/Markers/{Id}` | admin | Replaces the stored markers and writes them into Emby's chapters. |
| `DELETE /MediaPreviewBridge/Markers/{Id}` | admin | Removes the plugin's rows and stored markers. |

Ping returns this, with `"credits_end"` added to `Features` on supported Emby servers:

```json
{"Ok": true, "Version": "<plugin version>", "Features": ["markers"]}
```

The three marker calls return a `MarkersResponse`. In a `POST` answer, `Stored` is the number of this plugin's marker rows the item now shows. In a `GET` or `DELETE` answer it is 0.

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

#### Errors

- Answers are HTTP 200 JSON. An unknown or non-numeric id gives `Found: false, Error: "item not found"`.
- A body the plugin refuses gives `Found: true` with `Error` saying why, and nothing is stored.
- Emby answers 401 without a token and 403 for a user who isn't an administrator.
- When the store file or the item's chapters can't be written, the answer is HTTP 500 with the same JSON shape and `Error` set, and nothing changes.
- If Emby stops during a write, the next POST, DELETE or update of the item finishes it.

#### Intro and credits fields

- Send intro start and end together or not at all, with `0 <= IntroStartTicks < IntroEndTicks`.
- `CreditsStartTicks` is `>= 0`.
- `CreditsEndTicks` is optional. On a server advertising `credits_end` it must be greater than `CreditsStartTicks`, and older servers use only the start.
- Send at least one of intro or credits. Use `DELETE` to clear.

#### ReplaceOwn

Intro and credits are two separate types. `ReplaceOwn` decides what happens when the item already has rows of a type the plugin didn't write.

| `ReplaceOwn` | What happens |
|---|---|
| `false` (default) | Keeps those rows and adds none of its own for that type. |
| `true` | Replaces them with its own. |

The plugin's own earlier rows are always replaced. A skipped type is added at the item's next update if it has no rows by then.

#### FileSize and replaced files

`FileSize` (optional, bytes) is the size of the file the markers were detected on. The plugin also stores the item's path.

If the size or path no longer matches, the file was replaced:

- The markers are stored but not shown, and `Stale` is `true`.
- Nothing is written back, and the plugin's rows are removed at the item's next update.

Push markers for the new file to fix it. Without `FileSize`, or when the file can't be read, only the path is compared.

#### Replacing fields

`ReplacingIntroStartTicks`, `ReplacingIntroEndTicks`, `ReplacingCreditsStartTicks` and `ReplacingCreditsEndTicks` appear only while a write is under way, or after Emby stopped during one. They hold the plugin's markers the item showed before the write.

If you check which rows are the plugin's own, count these too. They go at the next POST, DELETE or item update.

#### Other behaviour

- With Emby Premiere's intro detection on for the library, Emby may detect an episode again and replace all its marker rows. The plugin's rows can be missing until the item's next update, and Media Preview Generator sends them again.
- The file's own chapters (`MarkerType: Chapter`) are kept on every write.
- Each item has one JSON file in `<emby-config>/plugins/MediaPreviewBridge.Emby/markers/`. The folder is logged at start-up as "Media Preview Bridge: marker store …".
- An unreadable or invalid file is logged once and counts as no markers. The next POST replaces it.
- Removing a video from the library deletes its stored markers.
- The scheduled task **Media Preview Bridge: clean up Intro & Credits markers** (**Scheduled Tasks → Maintenance**) deletes any left behind. It runs after every start and daily at 03:00.
- That task waits up to 10 minutes while Emby is starting or scanning, and skips the run if that doesn't end.

## Build

Run these in `plugins/emby`:

```bash
dotnet build -c Release -p:EmbyAbi=4.11
dotnet build -c Release -p:EmbyAbi=4.10
dotnet build -c Release -p:EmbyAbi=4.9
```

| `EmbyAbi` | `MediaBrowser.Server.Core` |
|---|---|
| 4.11 | 4.11.0.18-beta |
| 4.10 | 4.10.0.24-beta2 |
| 4.9 | 4.9.1.90 |

Emby's own assemblies are compile-only references, so `MediaPreviewBridge.Emby.dll` is the only DLL in the build output.
