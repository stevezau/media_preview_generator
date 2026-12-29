---
title: 'Plex "Generating loudness data": what it is and how to stop it'
heading: What "Generating loudness data" means in Plex
description: Plex is measuring how loud each audio track is, for Normalize Loudness. How to turn it off, make it
  finish sooner, or move it off your Plex server.
---

Plex is measuring how loud each audio track in your movies and episodes is. **Normalize Loudness** uses the result to quieten very loud scenes during playback. Plex Media Server 1.43.4 and newer do this by default for the whole library, including files added years ago ([Plex Support][plex-audio], [Plex forum](https://forums.plex.tv/t/plex-scanning-tv-library-for-loudness-data/946772)).

You can [turn it off](#how-to-stop-plex-generating-loudness-data), or keep it and [run it on this app's workers](#run-it-on-this-apps-workers) so your Plex server doesn't do the work.

## Do you need it?

Only if someone uses **Normalize Loudness**. It is off until a viewer turns it on in the player's **Playback Options**, and it makes Plex transcode the audio. It needs Plex Pass for the server's admin and for the viewer (or a Plex Home whose admin has it). **Boost Dialog** works without the analysis ([Plex Support][plex-audio]).

## How to stop Plex generating loudness data

- For the whole server, set **Settings → Library → Analyze audio tracks for loudness** to **Never**. This also stops it for music, where Plex uses it for loudness leveling.
- For one library, open **Edit → Advanced** and clear **Enable Loudness Analysis**.

Files already analysed keep their data, so Normalize Loudness still works on them.

## How to make it finish sooner

Plex reads every audio track from start to finish, so the time grows with the size of your library.

- Update Plex Media Server to 1.43.6 or newer, where the loudness analysis of video files is faster ([release notes](https://forums.plex.tv/t/plex-media-server/30447/722)). One user saw it go from one movie at a time to ten, with more CPU use ([forum](https://forums.plex.tv/t/plex-scanning-tv-library-for-loudness-data/946772)).
- Give Plex a longer maintenance window in **Settings → Scheduled Tasks** ([Plex Support](https://support.plex.tv/articles/202197488-scheduled-server-maintenance/)).
- [Run it on this app's workers](#run-it-on-this-apps-workers), which can be on another machine.

If it gets in the way of playback, check that **Analyze audio tracks for loudness** is on **As a scheduled task**, the default, so it runs only during your maintenance hours.

## Run it on this app's workers

Media Preview Generator runs the same kind of analysis on the CPUs you choose, including [another machine's](remote-nodes.md), at the hours you choose. It stores the measurements where Plex keeps them, so Normalize Loudness works as if Plex had made them.

## Turning it on

1. Run this app on the same machine as Plex with the Plex config folder mounted locally, or run a [Plex database node](remote-nodes.md) (version 1.3.0 or newer) beside a Plex on another machine. Plex must be running and must be version 1.43.4 or newer. A network-mounted database is refused.
2. Under **Servers → Edit → Processing → Loudness**, switch on **Analyse loudness for this server**. It is off by default for each Plex server.
3. On the **Libraries** tab, choose movie and TV libraries in the **Loudness** column. Both start on. Music and other non-video libraries can't be selected.
4. In **Settings → Workers**, enable a group with a CPU device that allows **Plex loudness**, with hours outside the **Pause schedule**. One worker runs one audio analysis at a time. GPU-only setups need CPU capacity added.

Loudness works with **Intro & Credits** off. **Setup Health** checks the connection, server, database and Plex version before you start a backfill. A file that no longer matches Plex's record is left unwritten and checked again later.

Trailers and other extras are skipped, because Plex doesn't take loudness for them. Music libraries aren't supported: Plex's music analysis includes album gain and fades that this feature doesn't produce.

## Running it

Files in enabled libraries get a loudness job from webhooks, and from scheduled scans and the Recently added scan when **Plex loudness** is ticked on the schedule. It doesn't wait for the file's previews or Intro & Credits. A webhook's job first waits for the webhook delay.

- For a backfill, choose **Start new job** on the Dashboard, then **Plex loudness**, for chosen libraries or all of them.
- For specific files or folders, choose **Process a file or folder**, select **Plex loudness**, and pick or paste the targets.
- A file Plex hasn't added to its library yet, or met while Plex was restarting or its database busy, is checked again on your retry schedule. The job row shows the countdown and attempt count, and **Retry now** skips the wait. After the retries end, files still unresolved show a failure, or a warning if other files succeeded. The Files panel gives the reason.

Loudness jobs default to Low priority. Without an available CPU worker a job stays pending ([Worker groups and availability](guides.md#worker-groups-and-availability)). The analysis runs at the **Loudness analysis priority** setting (0 to 19, default 10), so previews and Intro & Credits get most of a busy CPU.

An upgrade keeps tracks already measured unless you [choose to redo them](faq.md#after-an-upgrade-will-files-be-redone).

## Checking the results

Open a file in **Tools → Inspector**. Its **Loudness** section shows the measurements Plex reports for each audio track and whether Plex can normalize it. The player's **Normalize Loudness** setting is separate.

Plex keeps analysing on its own schedule too. Setup Health checks whether Plex also analyses loudness in the libraries this app measures, because there Plex repeats this app's work on the Plex machine's CPU. The check passes when Plex's server-wide **Analyze audio tracks for loudness** is **Never**, or when **Enable Loudness Analysis** is off in each library this app measures (in Plex, the library's **Edit → Advanced** settings).

The fix depends on what else Plex serves:

- If Plex has other libraries (music, or movie and TV libraries this app doesn't measure), **Turn off in this app's libraries** turns off Enable Loudness Analysis in only those libraries. Plex keeps analysing the others, so music loudness leveling and smart transitions keep working.
- If this app measures every movie and TV library and there is no music library, **Set to Never** changes Plex's server-wide schedule.

Either fix asks for confirmation. It is offered when this app has video libraries selected, can write to Plex and has a CPU device with loudness hours. Plex keeps using existing measurements for playback with its own analysis off. **Fix all** leaves it out.

## What it measures

For every audio track Plex has no loudness for yet, the app runs FFmpeg's `loudnorm` filter (target -16 LUFS, true peak -1 dBTP, loudness range 9 LU) over the whole track and stores the results in Plex. The source media is never rewritten. Once every audio track of a movie or episode has loudness, the app marks the item as analysed, so Plex doesn't analyze it again.

FFmpeg decodes audio differently from Plex, so a measurement can differ slightly from the one Plex would make, most of all for Dolby Digital Plus (EAC3) tracks.

Skipped without error: tracks already analysed, tracks FFmpeg can't decode (for example AV3A "Audio Vivid") and tracks whose audio format changes for too much of the track to measure. Library Health doesn't count these as to do. Existing partial or unrecognised loudness data is kept, and the track reports a failure that advises running Plex's own analysis.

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

[plex-audio]: https://support.plex.tv/articles/audio-track-enhancements-for-video/
