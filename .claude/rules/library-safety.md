---
paths:
  - "media_preview_generator/output/**"
  - "media_preview_generator/processing/**"
  - "media_preview_generator/servers/**"
  - "media_preview_generator/markers/publishers/**"
  - "media_preview_generator/loudness/**"
  - "media_preview_generator/voice/**"
  - "media_preview_generator/audio_jobs/**"
  - "media_preview_generator/plex_db/**"
  - "media_preview_generator/nodes/**"
  - "media_preview_generator/web/webhooks.py"
  - "media_preview_generator/web/webhook_*.py"
  - "media_preview_generator/web/plex_webhook_registration.py"
  - "media_preview_generator/web/plex_libraries.py"
  - "media_preview_generator/web/server_entry.py"
  - "media_preview_generator/web/settings_backups.py"
  - "media_preview_generator/web/system_info.py"
  - "media_preview_generator/web/routes/**"
  - "media_preview_generator/allowed_paths.py"
  - "media_preview_generator/path_mapping.py"
  - "media_preview_generator/utils.py"
  - "tests/**"
---

# Library safety rules

This app writes into other people's media libraries and server config folders. A wrong path corrupts a library,
and a path taken from a request can reach outside the folders the app is meant to touch. These rules cover every
code path that writes a preview, deletes one, or reads a path from outside. `safety-review` blocks changes
that break them.

1. **Write only preview outputs, only at these paths.** Nothing else under media paths, ever.
   - Plex: `{plex_config_folder}/Media/localhost/<h0>/<h[1:]>.bundle/Contents/Indexes/index-sd.bif`
     (`PlexBundleAdapter.bundle_bif_path`). `<h0>` is the first character of the bundle hash.
   - Plex chapter thumbnails: `Contents/Chapters/` in the same bundle, holding `chapter<N>.jpg`, the app's manifest
     `chapter-thumbnails.mpg.json` and short-lived `.mpg-chapter*` temp files and folders. Only
     `processing/chapters.py` writes or removes anything there.
   - Emby: `<video folder>/<video name>-<width>-<interval>.bif` beside the video (`EmbyBifAdapter`), plus its
     `.bif.meta` journal.
   - Jellyfin, default layout: `<video folder>/<video name>.trickplay/<width> - <w>x<h>/` beside the video.
   - Jellyfin, off-media layout: `<jellyfin_config_folder>/<trickplay root>/<id[:2]>/<id>/<width> - <w>x<h>/`
     (`JellyfinTrickplayAdapter.offmedia_sheet_dir`). It needs the item GUID and the configured config folder, and
     raises `ValueError` without either rather than guessing a path.
   - Jellyfin, both layouts: the `0.jpg.meta` journal inside the `<width> - <w>x<h>/` folder.
   - Intro & Credits markers, and the rows that show chapter thumbnails in Plex, go through a server's own publisher
     (`markers/publishers/`), never to a file under the media folder. The Emby and Jellyfin plugins also keep what they
     were sent in `markers/<item id>.json` (written through `<item id>.json.tmp`) inside their own data folder.
   - Loudness: the `ln:*` fields in Plex's `media_streams.extra_data` and `ln:loudnessAnalysisVersion` in
     `metadata_items.extra_data`, written only by `loudness/plex_db.py` and put back only by `loudness/undo.py`.
   - Voice activity: rows of `blob_type` 8 / `media_part` in Plex's `blobs.db`, the mark in `media_parts.extra_data`,
     and removal of `at:autoOffset*` from `media_stream_settings`, written only by `voice/plex_db.py`.
   - A new output location is a new rule here first. Ask the owner.

2. **Build output paths in one place.** Each adapter's `compute_output_paths` (or its path helper) derives the
   destination. A caller never concatenates a destination itself, so there is one path to audit per server type.

3. **Validate anything that becomes part of a path.**
   - A Plex bundle hash becomes a folder name under the Plex config folder, so a hash from Plex's own database is
     used only when it is exactly 40 hex digits (`_BUNDLE_HASH_RE` in `output/plex_bundle.py`); otherwise the app
     hashes the file itself.
   - Paths from users, webhooks and server responses go through `utils.sanitize_path()`. A user-supplied path that
     must stay inside a root goes through `safe_resolve_within()` (`allowed_paths.py`), which returns `None`
     for a null byte or an escape from the root. Never call `os.path.join` on a user path and write to it directly.

4. **Delete only what this app made.**
   - Superseded Emby sidecars (an earlier interval) are removed only when this app's `.meta` journal sits
     beside them. A `.bif` without one is Emby's own or older and stays.
   - Orphan sweeps delete, for a video that is gone, only what carries this app's note: a `.bif` with its `.meta`
     beside it, and the sheet folders of `<name>.trickplay` with a `0.jpg.meta` inside (the folder itself once empty).
     Everything else stays: it may be the server's own preview, or one from before the notes. Hidden staging and
     temp names (`.<name>.trickplay.staging`, `.<name>.trickplay.old`, `*.bif-tmp`, a sidecar's `<name>.bif.meta.tmp`)
     belong to a write in flight. The media folder clean-up removes them by their exact names, and only once untouched
     for an hour. An off-media publish does the same to the `.<id>.staging` and `.<id>.old` folders beside the one it
     writes. A sheet folder's `0.jpg.meta.tmp` stays until the next note written there replaces it.
   - A BIF write also removes its own target's leftover temps: the fixed `<stem>.bif-tmp` name whatever its age, and a
     `<stem>.<32 hex digits>.bif-tmp` once untouched for an hour or since before the app started.
   - A chapter run removes, under the folder's lock, the `.mpg-chapter-<8 characters>` folders and
     `.mpg-chapters-<8 characters>.json` files in the bundle's `Contents/Chapters/` once untouched for an hour.
   - Deleting one file's previews on request (`output/delete_preview.py`) derives each path again from rule 1, follows
     no link, and needs proof that this app made it: a frame interval in the header of a Plex BIF, the `.meta` note for
     Emby and Jellyfin. Anything else is reported as left in place.
   - A Plex publish, and that delete, also remove the `index-sd.bif.meta` an older version left beside the BIF.
   - Never delete anything under `/data*` that isn't one of the outputs above.

5. **Write atomically and re-check the source.** A BIF is packed to a temp file beside the target and renamed over
   it. Jellyfin trickplay goes to a sibling staging folder and is renamed into place, so a crash leaves the old
   output. Where the disk refuses to rename a folder, the sheets are replaced one by one through `.<sheet>.new`
   copies, `0.jpg` last, so a half-finished set never looks complete. `PlexBundleAdapter` re-checks the source file's
   fingerprint before publishing (`SourceFileChangedError`) so a file replaced mid-run never gets the old file's preview.

6. **Route a file only to the servers that own it.** `find_owning_servers` (`servers/ownership.py`) matches a path to
   the servers whose enabled libraries contain it. `resolve_per_item_pin` (`jobs/worker.py`) narrows that: a job's
   `server_id_filter` always wins, and a notification from a server publishes only to that server (Plex, Emby or
   Jellyfin). The exception is a Plex event sent to the shared `/api/webhooks/incoming` URL, which publishes to every
   owning server, as do Sonarr, Radarr and path-only bodies sent there. Test new routing with every server type (Plex,
   Emby, Jellyfin), not one.

7. **Never log tokens.** Plex tokens, access tokens and webhook secrets stay out of log lines, error text and URLs
   that reach a log.

8. **Mounts decide what is possible.** Plex output needs the Plex config folder mounted read-write. Emby and the
   default Jellyfin layout need the media folder mounted read-write. When a write fails with `EROFS` or `EACCES`,
   say which mount to change (see the messages in `emby_sidecar.py` and `plex_bundle.py`); do not retry elsewhere.
