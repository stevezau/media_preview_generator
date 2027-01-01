---
title: 'Plex "Generating loudness data": what it is and how to stop it'
heading: What "Generating loudness data" means in Plex
description: Plex is measuring how loud each audio track is, for Normalize Loudness. How to turn it off, make it
  finish sooner, or move it off your Plex server.
---

Plex is measuring how loud each audio track in your movies and episodes is. **Normalize Loudness** uses the result to quieten very loud scenes during playback.

Plex Media Server 1.43.4 and newer do this by default for the whole library, including files added years ago ([Plex Support][plex-audio], [Plex forum](https://forums.plex.tv/t/plex-scanning-tv-library-for-loudness-data/946772)).

You can [turn it off](#how-to-stop-plex-generating-loudness-data), or keep it and [run it on this app's workers](#run-it-on-this-apps-workers) so your Plex server doesn't do the work.

## Do you need it?

Only if someone uses **Normalize Loudness**. Each viewer has to turn it on in the player's **Playback Options**, and it makes Plex transcode the audio ([Plex Support][plex-audio]).

It needs Plex Pass for the server's admin and for the viewer (or a Plex Home whose admin has it). **Boost Dialog** works without the analysis.

## How to stop Plex generating loudness data

### Turn off loudness analysis for the whole server

Set **Settings → Library → Analyze audio tracks for loudness** to **Never**. This also stops it for music, where Plex uses it for loudness leveling.

### Turn off loudness analysis for one library

Open the library's **Edit → Advanced** and clear **Enable Loudness Analysis**.

Files already analysed keep their data, so Normalize Loudness still works on them.

## How to make it finish sooner

Plex reads every audio track from start to finish, so a bigger library takes longer.

- Update Plex Media Server to 1.43.6 or newer, which analyses video files faster ([release notes](https://forums.plex.tv/t/plex-media-server/30447/722)). One user saw it go from one movie at a time to ten, with more CPU use ([forum](https://forums.plex.tv/t/plex-scanning-tv-library-for-loudness-data/946772)).
- Give Plex a longer maintenance window in **Settings → Scheduled Tasks** ([Plex Support](https://support.plex.tv/articles/202197488-scheduled-server-maintenance/)).
- [Run it on this app's workers](#run-it-on-this-apps-workers), which can be on another machine.

If it gets in the way of playback, check that **Analyze audio tracks for loudness** is on **As a scheduled task**, the default. It then runs only during your maintenance hours.

## Run it on this app's workers

Media Preview Generator runs the same kind of analysis on the CPUs you choose, at the hours you choose, including on [another machine](remote-nodes.md). It stores the results where Plex keeps them, so Normalize Loudness works as if Plex had made them.

## Turning it on

You need Plex 1.43.4 or newer, and Plex must be running.

1. Let the app reach Plex's database:
   - Plex on the same machine as this app: mount the Plex config folder from the local disk. A network mount is refused.
   - Plex on another machine: run a [Plex database node](remote-nodes.md) (1.3.0 or newer) beside Plex.
2. Go to **Servers → Edit → Processing → Loudness** and switch on **Analyse loudness for this server**. It is off by default.
3. On the **Libraries** tab, choose movie and TV libraries in the **Loudness** column. They start on, and music can't be selected.
4. In **Settings → Workers**, enable a group with a CPU device that allows **Plex loudness**, with hours outside the **Pause schedule**. A GPU-only setup needs a CPU device added.

**Setup Health** checks the connection, server, database and Plex version before you start on your whole library. **Intro & Credits** can stay off.

Trailers and other extras are skipped, because Plex doesn't take loudness for them. Music libraries aren't supported.

## Running it

New files in enabled libraries get a loudness job from webhooks. A schedule makes one when **Plex loudness** is ticked on it.

The job doesn't wait for the file's previews or Intro & Credits. A webhook's job first waits for the webhook delay.

When another loudness job is already analysing a file, this job waits and checks the file again once that job is done with the file. A file that job analysed is not analysed again.
If that job has been stopped by its schedule's stop time, this job leaves the file to it and finishes without it.

| To analyse | On the Dashboard |
|---|---|
| Whole libraries | **Start new job**, then **Plex loudness** |
| Some files or folders | **Process a file or folder**, then **Plex loudness** |

A job you start yourself defaults to Low priority. A job from a webhook starts at Normal, or Low if **Incoming job priority** is Low.

A job stays pending until a CPU worker is available ([Worker groups and availability](guides.md#worker-groups-and-availability)). Previews and Intro & Credits get most of a busy CPU. You can change that with **Loudness analysis priority** (0 to 19, default 10).

### Files Plex isn't ready for

A file Plex hasn't added yet, or met while Plex was restarting or its database busy, is checked again on your retry schedule. **Retry now** skips the wait.

If a file is still unresolved after the last retry, the job shows a failure, or a warning if other files succeeded. The Files panel gives the reason.

A file that no longer matches Plex's record is left unwritten and checked again later.

An upgrade keeps tracks already measured unless you [choose to redo them](faq.md#after-an-upgrade-will-files-be-redone).

## Checking the results

Open a file in **Tools → Inspector**. Its **Loudness** section shows Plex's measurements for each audio track and whether Plex can normalize it. The player's **Normalize Loudness** setting is separate.

### Stop Plex repeating the work

Plex keeps analysing on its own schedule, on the Plex machine's CPU. Setup Health passes this check when one of these is true:

- Plex's **Analyze audio tracks for loudness** is **Never**.
- **Enable Loudness Analysis** is off in each library this app measures (the library's **Edit → Advanced** settings).

The button Setup Health offers depends on what else Plex serves.

| Plex also has | Button | What it changes |
|---|---|---|
| Music, or video libraries this app doesn't measure | **Turn off in this app's libraries** | Only this app's libraries |
| Nothing else | **Set to Never** | Plex's server-wide schedule |

With **Turn off in this app's libraries**, music loudness leveling and smart transitions keep working.

Either button asks you to confirm, and **Fix all** leaves it out. It appears once this app has video libraries selected, can write to Plex and has a CPU device with loudness hours. Plex keeps using existing measurements for playback.

## What it measures

The app measures every audio track Plex has no loudness for yet, over the whole track, with FFmpeg's `loudnorm` filter. The target is -16 LUFS, with a true peak of -1 dBTP and a loudness range of 9 LU.

Your media files are never changed. Once every audio track of a movie or episode has loudness, the app marks the item as analysed, so Plex doesn't analyse it again.

FFmpeg decodes audio differently from Plex, so a result can differ slightly, most of all for Dolby Digital Plus (EAC3) tracks.

These tracks are skipped without an error, and Library Health doesn't count them as to do:

- Tracks already analysed.
- Tracks FFmpeg can't decode, such as AV3A "Audio Vivid".
- Tracks whose audio format changes for too much of the track to measure.

A track with partial or unrecognised loudness data keeps it. The track reports a failure that tells you to run Plex's own analysis.

## Undoing it

Before each write, the app saves an undo record called `loudness-writes.jsonl`. If the record can't be saved, nothing is written.

| Who writes to Plex | Where the record is |
|---|---|
| The app | Its `/config` folder |
| Plex database node on Docker | The node's `/config` |
| Plex database node on Windows | `%LOCALAPPDATA%\MediaPreviewGenerator\node` |
| Plex database node on macOS | `~/Library/Application Support/MediaPreviewGenerator/node` |

If the app warns that it couldn't confirm a write, the loudness data is still in Plex's database. Keep `loudness-writes.jsonl`. Undo won't restore an unconfirmed write on its own.

To undo, stop Plex first. Then follow your case below. Each command has `--dry-run`, which only counts what would be restored. Run it again without `--dry-run` to restore.

### Undo from the app's Docker container

`--db` is Plex's database as the container sees it.

```bash
docker exec -it media-preview-generator python3 -m media_preview_generator.loudness.undo \
  --db "/path/to/com.plexapp.plugins.library.db" \
  --log /config/loudness-writes.jsonl \
  --dry-run
```

### Undo from a Plex database node on Docker

```bash
docker exec -it plex-marker-agent python3 -m media_preview_generator.loudness.undo \
  --db "/plex/Library/Application Support/Plex Media Server/Plug-in Support/Databases/com.plexapp.plugins.library.db" \
  --log /config/loudness-writes.jsonl \
  --dry-run
```

### Undo from a Plex database node on Windows

Run this in PowerShell. It finds its own record and Plex's database.

```powershell
& "$env:LOCALAPPDATA\Programs\MediaPreviewGenerator\PlexDbNode\PlexDbNode-debug.exe" --undo-loudness --dry-run
```

### Undo from a Plex database node on macOS

Run this in Terminal. It finds its own record and Plex's database.

```bash
~/Library/Application\ Support/MediaPreviewGenerator/PlexDbNode/PlexDbNode --undo-loudness --dry-run
```

### What undo restores

Use the original database at the same location. Undo refuses a copied, replaced or different database, and records without a database identity. Records for other servers and changed audio sources are left alone.

A track or item that still holds what the app wrote gets its old data back. If Plex changed it since, Plex's change stays and only the fields the app added are removed. If Plex changed those fields too, it is left alone.

[plex-audio]: https://support.plex.tv/articles/audio-track-enhancements-for-video/
