---
title: Plex loudness analysis on your own workers
heading: Plex loudness
description: Instead of waiting on Plex's Generating loudness data task, measure audio loudness on this app's workers
  and store it in Plex for Normalize Loudness.
---

Plex's **Normalize Loudness** needs each audio track analysed first. Plex does that itself in the background, shown as **Generating loudness data**. This app runs the same kind of analysis (FFmpeg's) on its CPU worker groups instead, alongside previews and Intro & Credits, and stores the measurements where Plex keeps them. Plex then treats the completed tracks as analysed.

## Turning it on

1. Run this app on the same machine as Plex with the Plex config folder mounted locally, or run a [Plex database node](remote-nodes.md) (version 1.3.0 or newer) beside a Plex on another machine. Plex must be running and must be version 1.43.4 or newer. A network-mounted database is refused.
2. Under **Servers → Edit → Processing → Loudness**, switch on **Analyse loudness for this server**. It is off by default for each Plex server.
3. On the **Libraries** tab, choose movie and TV libraries in the **Loudness** column. Both start on. Music and other non-video libraries can't be selected.
4. In **Settings → Workers**, enable a group with a CPU device that allows **Plex loudness**, with hours outside the **Pause schedule**. One worker runs one audio analysis at a time. GPU-only setups need CPU capacity added.

Loudness has its own switch. **Intro & Credits** can stay off, and its database-write confirmation isn't required. **Setup Health** checks the connection, server identity, database and Plex version before you start a backfill. Before each write the app checks that the file still matches Plex's record. A file that changed is left unwritten and checked again later.

Trailers and other extras are skipped, because Plex doesn't take loudness for them. Music libraries aren't supported: Plex's music analysis includes album gain and fades that this feature doesn't produce.

Playback still needs Plex Pass for the player account, or membership of a Plex Home whose admin has it. Normalize Loudness makes Plex transcode audio, and measuring here doesn't unlock it. See Plex's [Audio Track Enhancements for Video](https://support.plex.tv/articles/audio-track-enhancements-for-video/).

## Running it

Files in enabled libraries get a loudness job from webhooks, and from scheduled scans and the Recently added scan when **Plex loudness** is ticked on the schedule. It starts as soon as a loudness worker is free, without waiting for the file's previews or Intro & Credits. Chapter thumbnails stay part of the Previews job.

- For a backfill, choose **Start new job** on the Dashboard, then **Plex loudness**, for chosen libraries or all of them.
- For specific files or folders, choose **Process a file or folder**, select **Plex loudness**, and pick or paste the targets.
- A file Plex hasn't added to its library yet, or met while Plex was restarting or its database busy, is checked again on your retry schedule. The job row shows the countdown and attempt count, and **Retry now** skips the wait. After the retries end, files still unresolved show a failure, or a warning if other files succeeded. The Files panel gives the reason.

Loudness jobs default to Low priority and use the shared priorities, job limit, pause and cancel controls. Without eligible CPU capacity a job stays pending and keeps its work. It never runs in a GPU worker slot ([Worker groups and availability](guides.md#worker-groups-and-availability)). Decoding audio gains nothing from a GPU. The analysis runs at the **Loudness analysis priority** setting (0 to 19, default 10), so previews and Intro & Credits get most of a busy CPU.

After an upgrade improves loudness analysis, tracks measured earlier are kept unless you choose to redo them. See [After an upgrade, will files be redone?](faq.md#after-an-upgrade-will-files-be-redone)

## Checking the results

Open a file in **Tools → Inspector**. Its **Loudness** section shows the measurements Plex reports for each audio track and whether normalization is available. It also shows complete Plex results when this app's analysis is off. Availability means Plex can normalize the track. The player's **Normalize Loudness** setting is separate.

The Inspector tells missing measurements, incomplete results and an unreachable server apart. It only reads, and never changes metadata or starts a job. The job banner names **Plex loudness** separately from Previews and Intro & Credits.

Plex keeps analysing on its own schedule too. The app keeps complete Plex measurements it finds before it writes, and once an item is marked complete, Plex's regular analysis skips it.

Setup Health checks whether Plex also analyses loudness in the libraries this app measures, because there Plex repeats this app's work on the Plex machine's CPU. The check passes when Plex's server-wide **Analyze audio tracks for loudness** is **Never**, or when **Enable Loudness Analysis** is off in each library this app measures (in Plex, the library's **Edit → Advanced** settings).

The fix depends on what else Plex serves:

- If Plex has other libraries (music, or movie and TV libraries this app doesn't measure), **Turn off in this app's libraries** turns off Enable Loudness Analysis in only those libraries. Plex keeps analysing the others, so music loudness leveling and smart transitions keep working.
- If this app measures every movie and TV library and there is no music library, **Set to Never** changes Plex's server-wide schedule.

Either fix asks for confirmation. It is available when this app has video libraries selected, its writer is ready and a CPU device has usable loudness hours. Neither turns on this app's analysis, changes its library selection or erases measurements, and Plex keeps using this app's measurements for playback leveling with its own analysis off. Busy workers don't block the fix. Missing or unusable CPU hours do. **Fix all** leaves it out, and installing or upgrading the app never changes this Plex setting.

## What it measures

For every audio track Plex has no loudness for yet, the app runs FFmpeg's `loudnorm` filter (target -16 LUFS, true peak -1 dBTP, loudness range 9 LU, the settings Plex Media Server 1.43.4 uses) over the whole track and stores the results in Plex under the names Plex uses. The source media is never rewritten, and the rest of the track's data is kept. Once every audio track of a movie or episode has loudness, the app also marks the item as analysed, as Plex does, so Plex doesn't analyze it again.

FFmpeg decodes audio differently from Plex, so a measurement can differ slightly from the one Plex would make, most of all for Dolby Digital Plus (EAC3) tracks.

Skipped without error: tracks Plex or an earlier job already analysed, and tracks FFmpeg can't decode (for example AV3A "Audio Vivid") and tracks whose audio format changes partway through for too long to measure, which Library Health doesn't count as to do. Existing partial or unrecognised loudness data is kept, and the track reports a failure that advises running Plex's own analysis.

## Undoing it

Before each write, the app saves an undo record in `loudness-writes.jsonl` in its config folder. Through a Plex database node, the node keeps this record in its own `/config` instead (on the Windows node, in `%LOCALAPPDATA%\MediaPreviewGenerator\node`; on the macOS node, in `~/Library/Application Support/MediaPreviewGenerator/node`), because undo has to run beside the database file. If the record can't be saved, the write is cancelled.

If the app warns that it couldn't confirm a write, the loudness data is still in Plex's database. Keep `loudness-writes.jsonl`. Undo won't restore an unconfirmed write on its own.

To restore the affected tracks and items, stop Plex and run, in the app's container (or the node's):

```
docker exec -it media-preview-generator python3 -m media_preview_generator.loudness.undo \
  --db "/path/to/com.plexapp.plugins.library.db" --log /config/loudness-writes.jsonl
```

`--db` is Plex's database as the container sees it. Add `--dry-run` to count what would be restored first.

On the Windows Plex database node there is no container. Stop Plex and run `PlexDbNode-debug.exe --undo-loudness` from `%LOCALAPPDATA%\Programs\MediaPreviewGenerator\PlexDbNode` (add `--dry-run` first). It finds its own record, and Plex's database from that record.

On the macOS Plex database node, quit Plex and run `PlexDbNode --undo-loudness` from `~/Library/Application Support/MediaPreviewGenerator/PlexDbNode` (add `--dry-run` first). It finds its record and Plex's database the same way.

Use the original database at the same mounted location. Undo refuses a copied, replaced or different database, and logs without database identity. Records for other servers and changed audio sources are left alone.

A track or item still holding exactly what the app wrote gets its old data back. One Plex changed since keeps Plex's change and loses only the fields the app added, and is left alone if Plex changed those fields too.
