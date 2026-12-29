---
title: Skip Intro and Skip Credits detection for Plex, Emby and Jellyfin
heading: Skip Intro and Skip Credits
description: Set up Skip Intro and Skip Credits for Plex, Jellyfin and Emby. Check subscriptions, node or plugin requirements, then inspect one file.
---

Media Preview Generator detects where each file's intro and end credits are and sends those points to Plex, Emby and Jellyfin, so viewers get a skip button. Each file is detected once, and every server that has the file gets the same answer. It stays off until you [turn it on](guides.md#turning-it-on) for a server.

## What viewers get, and what each server needs

Plex: Skip Intro and Skip Credits buttons. The server needs Plex Pass, and so do viewers, or a Plex Home whose admin has it. Without it, Plex hides skip buttons altogether. Plex has no way for another app to add markers, so the app writes them into Plex's own database after you confirm once per server. That only works on the Plex machine, so either run the app there or run a [Plex database node](remote-nodes.md) next to Plex.

Jellyfin 10.11 or 12.0: Jellyfin shows skip segments that a plugin provides ([Jellyfin docs](https://jellyfin.org/docs/general/server/metadata/media-segments/)), and this app's [Media Preview Bridge plugin](guides.md#jellyfin-the-media-preview-bridge-plugin), the one trickplay uses, provides them. Viewers get Skip Intro and Skip Credits, plus Skip Recap, and Skip Preview for a preview you add in the Inspector.

Emby 4.9, 4.10 or 4.11: Skip Intro, and Skip Credits through Emby's Up Next prompt. It works through this app's [Media Preview Bridge for Emby plugin](guides.md#emby-the-media-preview-bridge-for-emby-plugin). Skip Intro also needs Emby Premiere. The credits prompt doesn't. Emby before 4.11.0.14 has no credits end, so skipping credits goes to the end of the file, past any scene after the credits. On 4.11.0.14 or newer the plugin sends the credits end too, so a scene after the credits stays.

Plex and Emby can have markers of their own. With **Use this app's markers**, the default, this app's markers replace them. **Keep Plex's** or **Keep Emby's** leaves them alone. For what each server offers by itself, see the [comparison](comparison.md).

![The Inspector on one episode: its thumbnails along a timeline, the intro and credits marked on it for this app, Plex and Jellyfin, and what each detection source found](images/markers.webp)

*Tears of Steel, (CC) Blender Foundation \| mango.blender.org, [CC BY 3.0](https://creativecommons.org/licenses/by/3.0/).*

## Set up and check the first result

1. [Install Media Preview Generator](getting-started.md) and connect your server. In **Servers**, edit the server, then open **Processing → Intro & Credits** and turn on **Send Intro & Credits markers to this server**. Complete that server's database-write confirmation or plugin setup before starting work. If Plex runs on another machine, first set up a [Plex database node](remote-nodes.md) there.
2. Choose the libraries in the same server's **Libraries** tab. The **Intro & Credits** and **Previews** selections are independent. Use **Setup Health** to check the server's requirements.
3. Review detection sources under **Settings → Intro & Credits**, then start an Intro & Credits job for the libraries you chose ([full guide](guides.md#intro--credits)).
4. Open **Tools → Inspector** and inspect a known episode or movie. Compare the markers with the video, and adjust or lock one if needed.

## How it detects intros and credits

Detection looks in:

- **Chapters** already in the file.
- **Online skip databases:** TheIntroDB, IntroDB.app and SkipDB. You can also [share chapter times and times you set](guides.md#sharing-with-theintrodb) with TheIntroDB.
- **The theme song** a season's episodes share (TV only).
- **The credit roll itself**, read from the text on screen near the end of the file.
- **Markers already on your servers**, as a second opinion. They never decide on their own.

When the sources can't settle an intro or credits, it writes nothing. You can still add or adjust one in the Inspector.

## When it runs

- When Sonarr or Radarr imports a file, the app creates a separate job for each feature that is on, such as previews and
  Intro & Credits. They run as workers become free.
- Start an Intro & Credits job for the libraries you choose, or put one on a schedule.
- It runs on any [worker group](guides.md#worker-groups-and-availability) that allows Intro & Credits, in the same job queue and with the same priorities as previews.

After an upgrade improves detection, older results are kept unless you choose to redo them. See [After an upgrade, will files be redone?](faq.md#after-an-upgrade-will-files-be-redone)

## Limits

Sports libraries start switched off. A broadcast's on-screen text is easily taken for credits.

Movies have little online coverage, so they mostly rely on the credit roll.

Broadcast TV with channel logos or scores on screen is a weak spot. It sometimes skips into the story.

Shows with burned-in captions through the story may get no credits marker from on-screen text when the credits run over story footage.
