---
title: Skip Intro and Skip Credits detection for Plex, Emby and Jellyfin
heading: Skip Intro and Skip Credits
description: Set up Skip Intro and Skip Credits for Plex, Jellyfin and Emby. Check subscriptions, node or plugin requirements, then inspect one file.
---

Media Preview Generator finds where each file's intro and end credits are and sends those points to Plex, Emby and
Jellyfin, so viewers get a skip button. Each file is checked once, and every server that has it gets the same answer. It
stays off until you [turn it on](guides.md#turning-it-on) for a server.

## What viewers get, and what each server needs

### Skip buttons on Plex

Viewers get Skip Intro and Skip Credits.

- The server needs Plex Pass, and so do viewers (or a Plex Home whose admin has it). Without it, Plex hides skip buttons
  altogether.
- The app writes markers into Plex's own database, after you confirm once per server. Plex offers no other way for an app to
  add them.
- That only works on the Plex machine. Run the app there, or run a [Plex database node](remote-nodes.md) next to Plex.

### Skip buttons on Jellyfin

Viewers get Skip Intro, Skip Credits and Skip Recap, plus Skip Preview for a preview you add in the Inspector.

- You need Jellyfin 10.11 or 12.0.
- Install this app's [Media Preview Bridge plugin](guides.md#jellyfin-the-media-preview-bridge-plugin), the one trickplay
  uses. Jellyfin shows skip segments only when a plugin provides them
  ([Jellyfin docs](https://jellyfin.org/docs/general/server/metadata/media-segments/)).

### Skip buttons on Emby

Viewers get Skip Intro, and Skip Credits through Emby's Up Next prompt.

- You need Emby 4.9, 4.10 or 4.11.
- Install this app's [Media Preview Bridge for Emby plugin](guides.md#emby-the-media-preview-bridge-for-emby-plugin).
- Skip Intro also needs Emby Premiere. The credits prompt doesn't.

On Emby 4.11.0.14 or newer, the plugin sends where the credits end, so a scene after the credits stays. On older Emby,
skipping credits goes to the end of the file, past any scene after them.

### Markers Plex or Emby already have

With **Use this app's markers** (the default), this app's markers replace the server's own. **Keep Plex's** or **Keep
Emby's** leaves them alone. For what each server offers by itself, see the [comparison](comparison.md).

![The Inspector on one episode: its thumbnails along a timeline, the intro and credits marked on it for this app, Plex and Jellyfin, and what each detection source found](images/markers.webp)

*Tears of Steel, (CC) Blender Foundation \| mango.blender.org, [CC BY 3.0](https://creativecommons.org/licenses/by/3.0/).*

## Set up and check the first result

1. [Install Media Preview Generator](getting-started.md) and connect your server.
2. If Plex runs on another machine, set up a [Plex database node](remote-nodes.md) there.
3. In **Servers**, edit the server, open **Processing → Intro & Credits** and turn on **Send Intro & Credits markers to this
   server**.
4. Finish that server's database-write confirmation or plugin setup.
5. On the server's **Libraries** tab, choose libraries in the **Intro & Credits** column. It is separate from **Previews**.
6. Check the server's requirements on **Setup Health**.
7. Review the sources under **Settings → Intro & Credits**.
8. Start an Intro & Credits job for those libraries ([full guide](guides.md#intro--credits)).
9. Open **Tools → Inspector** on a known episode or movie and compare the markers with the video. Adjust or lock one if
   needed.

## How it detects intros and credits

Detection looks in:

- Chapters already in the file.
- The online skip databases TheIntroDB (off until you turn it on), IntroDB.app and SkipDB.
- The theme song a season's episodes share (TV only).
- The text of the credit roll near the end of the file.
- Markers already on your servers, as a second opinion. They never decide on their own.

When the sources can't settle an intro or credits, it writes nothing. You can still add or adjust one in the Inspector.

You can also [share chapter times and times you set](guides.md#sharing-with-theintrodb) with TheIntroDB.

## When it runs

- When Sonarr or Radarr imports a file, the app creates a separate job for each feature that is on, such as previews and
  Intro & Credits. They run as workers become free.
- You can start a job for the libraries you choose, or put one on a schedule.
- It runs on any [worker group](guides.md#worker-groups-and-availability) that allows Intro & Credits, in the same job queue
  and with the same priorities as previews.

When another Intro & Credits job is already detecting a file's markers, this job waits and checks the file again once
that job is done with the file. If that job has been stopped by its schedule's stop time, this job leaves the file to it
and finishes without it.

After an update improves detection, older results are kept unless you choose to redo them. See
[After an upgrade, will files be redone?](faq.md#after-an-upgrade-will-files-be-redone)

## Limits

- Sports libraries start switched off. A broadcast's on-screen text is easily taken for credits.
- Movies have little online coverage, so they mostly rely on the credit roll.
- Broadcast TV with channel logos or scores on screen is a weak spot. It sometimes skips into the story.
- Shows with captions burned in through the story may get no credits marker when the credits run over story footage.
