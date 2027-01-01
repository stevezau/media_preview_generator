---
title: Plex subtitle auto-sync with voice activity
heading: Plex voice activity
description: Find where people speak in each file on this app's workers and store it in Plex, so Plex's Auto-Sync Subtitles can sync subtitles.
---

Plex Pass's **Auto-Sync Subtitles** shifts an external SRT subtitle to line up with the dialogue. It needs voice activity: a record of where people speak in each video.

This app makes voice activity on its CPU workers and stores it in Plex, including for files where Plex's own detection fails. Files Plex has already done are kept.

This works with Plex only. Emby and Jellyfin have no voice activity or subtitle auto-sync.

## Turning it on

You need Plex 1.43.4 or newer, and Plex must be running.

1. Let the app reach Plex's database:
   - Plex on the same machine as this app: mount the Plex config folder from the local disk. A network mount is refused.
   - Plex on another machine: run a [Plex database node](remote-nodes.md) (1.3.0 or newer) beside Plex.
2. Go to **Servers → Edit → Processing → Voice activity** and switch on **Find voice activity for this server**. It is off by default.
3. On the **Libraries** tab, choose movie and TV libraries in the **Voice** column. They start on, and music can't be selected.
4. In **Settings → Workers**, enable a group with a CPU device that allows **Plex voice activity**, with hours outside the **Pause schedule**. A GPU-only setup needs CPU workers added.

**Setup Health** checks the connection, database, libraries, CPU workers and speech model before you start on your whole library. See [Plex voice activity in Setup Health](guides/previews-readiness.md#plex-voice-activity).

## Running it

New files in enabled libraries get a voice activity job from webhooks. A schedule makes one when **Plex voice activity** is ticked on it.

The job doesn't wait for the file's previews. A webhook's job first waits for the webhook delay.

When another voice activity job is already analysing a file, this job waits and checks the file again once that job is done with the file. A file that job analysed is not analysed again.
If that job has been stopped by its schedule's stop time, this job leaves the file to it and finishes without it.

| To process | On the Dashboard |
|---|---|
| Whole libraries | **Start new job**, then **Plex voice activity** |
| Some files or folders | **Process a file or folder**, then **Plex voice activity** |

A job you start yourself defaults to Low priority. A job from a webhook starts at Normal, or Low if **Incoming job priority** is Low. A job stays pending until a CPU worker is available.

A file Plex hasn't added yet, or met while Plex was restarting or its database busy, is checked again on your retry schedule. **Retry now** skips the wait.

## Checking the results

- In **Tools → Library Health**, the **Voice** column of each Plex library shows how many files have voice activity and how many are missing. It can start a job for the missing files.
- In **Tools → Inspector**, a file's **Voice activity** section shows what Plex has for it, per Plex server.

## Using it in Plex

Plex remembers the shift it works out for each subtitle. When this app writes or replaces a file's voice activity, it clears those shifts, so Plex works them out again.

## Plex's own voice activity detection

Plex also detects voice activity in new files, on the Plex machine's CPU, and replaces this app's data. Setup Health passes its **Plex voice activity** check when one of these is true:

- Plex's **Generate voice activity data** is **Never**.
- **Enable voice activity detection** is off in each library this app uses (the library's **Edit → Advanced** settings).

The button Setup Health offers depends on what else Plex serves. Music libraries don't count, because Plex makes voice activity only for video.

| Plex also has | Button | What it changes |
|---|---|---|
| Video libraries this app doesn't use | **Turn off in this app's libraries** | Only this app's libraries |
| No other video libraries | **Set to Never** | Plex's server-wide setting |

Either button asks you to confirm, and **Fix all** leaves it out. It appears once this app has video libraries selected, can store voice activity and has a CPU device with voice activity hours. Plex keeps using existing data for auto-sync.

## Dolby tracks

Results on Dolby tracks (AC3, EAC3, TrueHD) can differ slightly from Plex's.

## Which audio track

This app picks the same track Plex would, in this order:

1. The audio track the Plex owner account has selected for that file.
2. The first track in the owner's default audio language.
3. The first audio track.

If FFmpeg can't decode that track, the app tries the others.
