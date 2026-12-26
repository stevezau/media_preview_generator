---
title: Plex subtitle auto-sync with voice activity
heading: Plex voice activity
description: Find where people speak in each file on this app's workers and store it in Plex, so Plex's Auto-Sync Subtitles can sync subtitles.
---

Plex Pass's **Auto-Sync Subtitles** shifts an external SRT subtitle to line up with the dialogue. It needs voice activity: where people speak in each video. This app finds it on its CPU workers and stores it in Plex, including for files where Plex's own detection fails. Files Plex has already done are kept.

Plex only. Emby and Jellyfin have no voice activity or subtitle auto-sync.

## Turning it on

1. Run this app on the same machine as Plex with the Plex config folder mounted locally, or run a [Plex database node](remote-nodes.md) (version 1.3.0 or newer) beside a Plex on another machine. A network-mounted database is refused.
2. Under **Servers → Edit → Processing → Voice activity**, switch on **Find voice activity for this server**. It is off by default for each Plex server.
3. On the **Libraries** tab, choose movie and TV libraries in the **Voice** column. Both start on. Music and other non-video libraries can't be selected.
4. In **Settings → Workers**, enable a group with a CPU device that allows **Plex voice activity**, with hours outside the **Pause schedule**. One worker handles one file at a time. GPU-only setups need CPU workers added.

**Setup Health** checks the connection, the database, the chosen libraries, the CPU workers and the speech model before you start a backfill. See [Plex voice activity in Setup Health](guides/previews-readiness.md#plex-voice-activity).

## Running it

Files in enabled libraries get a voice activity job from webhooks, and from scheduled scans and the Recently added scan when **Plex voice activity** is ticked on the schedule. It doesn't wait for the file's previews. A webhook's job first waits for the webhook delay.

- For a backfill, choose **Start new job** on the Dashboard, then **Plex voice activity**, for chosen libraries or all of them.
- For specific files or folders, choose **Process a file or folder**, select **Plex voice activity**, and pick or paste the targets.
- A file Plex hasn't added to its library yet, or met while Plex was restarting or its database busy, is checked again on your retry schedule. **Retry now** skips the wait.

Voice activity jobs default to Low priority. Without an available CPU worker a job stays pending.

## Checking the results

- In **Tools → Library Health**, the **Voice** column of each Plex library shows how many files have voice activity and how many are missing. It can start a job for the missing files.
- In **Tools → Inspector**, a file's **Voice activity** section shows what Plex has for it, per Plex server.

## Using it in Plex

Plex remembers the shift it works out for each subtitle. When this app writes or replaces a file's voice activity, it clears those shifts for that file, so Plex works them out again.

## Plex's own voice activity detection

Plex also detects voice activity in new files, on the Plex machine's CPU, and replaces this app's data. Setup Health checks this in the **Plex voice activity** section. The row passes when Plex's **Generate voice activity data** is **Never**, or when **Enable voice activity detection** is off in each library this app uses (in Plex, the library's **Edit → Advanced** settings).

The fix depends on what else Plex serves:

- If Plex has movie or TV libraries this app doesn't use, **Turn off in this app's libraries** turns the switch off in only this app's libraries.
- Otherwise **Set to Never** changes Plex's server-wide setting. A music library doesn't count, because Plex makes voice activity only for video.

Either fix asks for confirmation. It is offered when this app has video libraries selected, can store voice activity and has a CPU device with voice activity hours. Plex keeps using existing data for auto-sync. **Fix all** leaves it out.

## Dolby tracks

Results on Dolby tracks (AC3, EAC3, TrueHD) can differ slightly from Plex's.

## Which audio track

This app uses the first audio track in the language of the Plex owner account's audio setting, or the first audio track when none matches.
