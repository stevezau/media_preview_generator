---
title: Plex, Jellyfin and Emby preview thumbnail generation compared
heading: Media Preview Generator vs Plex, Jellyfin and Emby built-in thumbnail generation
description: Built-in generators need no setup. Media Preview Generator adds GPU decoding, per-file triggers and one decode
  for several servers, but needs Docker.
facts_checked: 2026-12-29
---

This is my project, so weigh this page accordingly. Each claim about a built-in generator links its source (such as [P1][p1], listed under Sources). Forum posts are marked as user reports. Spot something wrong or out of date? [Open an issue](https://github.com/stevezau/media_preview_generator/issues/new?labels=docs&title=Comparison%20correction) and I'll fix it.

If your server's built-in preview generator keeps up with your library, keep using it. Media Preview Generator is for when it doesn't. It runs FFmpeg with GPU decoding in its own Docker container, and starts on each new file when Sonarr, Radarr or the media server reports it. If you run more than one of Plex, Emby and Jellyfin, it decodes each file once and writes each server's own format. The cost is setup: a container, GPU passthrough, and write access to where each server keeps its previews.

## First, decide which problem you have

- Previews take days to appear across a big library. The built-ins run on the CPU by default ([P1][p1], [J1][j1], [E1][e1]). Tune [Plex's settings](plex-preview-thumbnails-gpu.md#speed-it-up-with-plexs-own-settings) or [Jellyfin's](jellyfin-trickplay-gpu.md#start-with-jellyfins-own-settings) first, then move the work to a GPU.
- A new episode has no previews for hours. The built-ins work on a schedule or a library scan ([P2][p2], [J2][j2], [E2][e2]), not when Sonarr or Radarr imports a file.
- HDR previews look grey, or Dolby Vision looks green. See the HDR / Dolby Vision row below.
- You run more than one of Plex, Emby and Jellyfin. Each built-in decodes the file again for its own server.
- Plex is busy "Generating loudness data". You can [turn that off or move it to another CPU](plex-loudness-normalization.md).
- Skip Intro or Skip Credits never shows up, or only on some titles. See the Skip Intro row below, and [the other tools that make markers](#other-tools-you-may-see-suggested).

If none of these apply, keep the built-in.

## Side by side

| | Media Preview Generator | Plex built-in | Jellyfin trickplay (10.9+) | Emby built-in |
|---|---|---|---|---|
| **GPU decoding** | Yes: NVIDIA, Intel and AMD on Linux, NVIDIA on Windows, Apple silicon through a macOS worker node. The CPU takes over if GPU decode fails. [Platforms](getting-started.md#gpu-acceleration) | No GPU option documented. Plex calls it CPU-intensive. [P1][p1] | Optional hardware decode and MJPEG encode. Both off by default. [J1][j1] | No GPU option. An Emby developer wrote in 2023 that tests found no benefit from one. [E1][e1] |
| **Where it runs** | Its own container, on the media server's host or another machine. Other machines can join as [worker nodes](remote-nodes.md). | Inside Plex Media Server | Inside Jellyfin, one video at a time. By default FFmpeg runs at below-normal priority with 1 thread. [J1][j1] | Inside Emby Server |
| **When it runs** | Per file on a webhook (Sonarr, Radarr, Plex, Emby, Jellyfin, Tdarr, custom). Also Recently Added polling, cron/interval schedules, or manual. | During scheduled maintenance, and optionally when media is added [P2][p2] | A scheduled task, and optionally during library scans [J1][j1] [J2][j2] | A scheduled task and library scans [E2][e2] |
| **Servers covered** | Plex, Emby and Jellyfin, any mix and number. One decode per file. | Plex | Jellyfin | Emby |
| **HDR / Dolby Vision** | Tone-maps HDR10, HLG, HDR10+. Dolby Vision Profiles 7 and 8 use the HDR10 layer. Dolby Vision Profile 5 needs an NVIDIA, Intel or Apple silicon GPU, or another GPU with a hardware Vulkan driver. | Not tone-mapped, Plex staff said in 2021. Users report washed-out HDR and green Dolby Vision. [P3][p3] | Tone-mapped only if transcoding tone mapping is on. [J3][j3] With it off, Dolby Vision can look green. [J4][j4] | Tone-mapped since Emby 4.8. [E3][e3] |
| **Output location** | Each server's own location: Plex config folder; Emby BIF next to the video; Jellyfin trickplay next to the video, or in Jellyfin's data folder with the plugin | BIF files in the Plex config folder [P4][p4] [P2][p2] | Jellyfin's data folder, or next to the video when "save with media" is on [J1][j1] | Next to the video or in Emby's metadata folder [E4][e4] |
| **Skip Intro / Skip Credits** | Plex, Emby and Jellyfin, detected once per file. Plex needs Plex Pass on the server and for viewers. Emby and Jellyfin need this app's plugin. Emby Skip Intro needs Premiere. You can move, add or lock a marker by hand. [Requirements](skip-intro-credits.md) | TV intros, and credits on episodes and movies. Needs Plex Pass for the server's admin and for each viewer (or their Plex Home). [P7][p7] [P8][p8] | No detection of its own. Jellyfin 10.10 and later store skip segments that a plugin makes, and its web player offers to skip them. Jellyfin's own plugin makes them from chapter names. [J6][j6] | Detects TV intros, one season at a time. Skip Intro is an Emby Premiere feature. [E6][e6] [E5][e5] The 4.11 beta also detects credits. [E7][e7] |
| **Setup** | Docker container, GPU passthrough, mounts, path mappings if paths differ, server sign-in | One setting | Per-library setting plus trickplay options | Per-library setting |
| **Price** | Free, MIT licence | Free. No Plex Pass needed. [P5][p5] | Free, open source | Free. No Emby Premiere needed. [E5][e5] |

The mounts depend on the server: the Plex config folder read-write for Plex, and the media folder read-write for Emby and for Jellyfin's default layout. Jellyfin output needs Jellyfin 10.10 or newer. See [Volume mounts](getting-started.md#volume-mounts) and [Setup Health](guides/previews-readiness.md#version).

With several servers, each still gets its own format and place ([Per-vendor output formats](multi-server.md#per-vendor-output-formats)).

## Loudness and voice activity in Plex

Plex does both of these itself, on the Plex machine's CPU. This app can do them on CPU workers you choose, including another machine's, and stores the results in Plex.

- **Loudness analysis**, for **Normalize Loudness**. Plex runs it by default from version 1.43.4, during scheduled maintenance. It can also run as files are added. [P9][p9] [How to move it](plex-loudness-normalization.md)
- **Voice activity**, for **Auto-Sync Subtitles**. Plex leaves it off by default and reads each video's first audio track. [P10][p10] [How to move it](plex-subtitle-auto-sync.md)

Both playback features need Plex Pass.

## What the built-ins do better

- They are already in the server. There is no container to run, no GPU to pass through and no path mapping to get right.
- There is one system to maintain.
- They already have write access to where previews are stored. This app needs write access to the Plex config folder, or to your media folders for Emby and Jellyfin.
- Jellyfin has hardware options of its own. On a Jellyfin-only server with a spare Intel or AMD GPU, its own settings may be enough. See [Jellyfin trickplay](jellyfin-trickplay-gpu.md).

## Which should you use?

- One server, a small or slow-growing library, and overnight is soon enough: use the built-in.
- Jellyfin only: first try Jellyfin's hardware decoding, key-frame-only extraction and a higher thread count. Move to this app if a backlog still takes too long, or you want the work on another machine.
- Plex with a large backlog, or new files that should have previews within minutes: use this app. See [Plex preview thumbnails and GPUs](plex-preview-thumbnails-gpu.md).
- Two or more servers holding the same files: use this app.
- Emby with a large library: use this app if your storage is fast enough to keep a GPU busy. If disks are the bottleneck, neither option will be fast. See [Emby BIF thumbnails](emby-bif-thumbnails-gpu.md).
- HDR or Dolby Vision thumbnails look wrong: see [HDR and Dolby Vision thumbnails](hdr-dolby-vision-thumbnails.md).
- Windows with an AMD or Intel GPU, or a Mac: Docker can't reach those GPUs, so this app runs on the CPU there. A Mac with Apple silicon can use its GPU as a [worker node](remote-nodes.md). Otherwise the built-in is simpler, unless you run the container on a Linux host ([Getting started](getting-started.md#windows)).
- No Docker, or you can't give a container write access to where previews are stored: use the built-in. For Jellyfin, [off-media mode](guides/previews-readiness.md#jellyfin-config-folder) needs write access to Jellyfin's config folder instead of the media.
- You need Plex chapter thumbnails: they are optional, off by default, made on the CPU and support Plex 1.43.4 or newer. See the [requirements and limits](guides.md#plex-chapter-thumbnails).
- You need a single BIF for a Roku app or one file: a small tool such as [bifgen](https://github.com/entrez/bifgen) is enough.

> [!NOTE]
> Speed depends on the GPU, codec, storage and frame interval. This app defaults to one frame every 10 seconds, and Plex documents a default of one every 2 seconds, read from key frames only [P6][p6], so compare at the same interval.

## Other tools you may see suggested

- The "MediaInfo for Emby" plugin isn't needed for HDR-to-SDR tone mapping of BIF thumbnails. Emby 4.8 and newer does this itself, and the plugin's own HDR thumbnail generator is disabled. [E3][e3]
- [Intro Skipper](https://github.com/intro-skipper/intro-skipper) is a Jellyfin plugin that finds intros and credits inside Jellyfin, with no extra container. Its current version needs Jellyfin 12.4.0 or newer. If Jellyfin is your only server and it has CPU to spare, start there. [T1][t1]
- [EmbyCredits](https://github.com/yocksers/EmbyCredits) is an Emby plugin that finds the end credits of TV episodes from on-screen text, audio or black frames. [T2][t2]
- TheIntroDB has an [Emby plugin](https://github.com/TheIntroDB/emby-plugin) that fetches intro and credits times from its online database. It doesn't analyse your files. [T3][t3]
- [plex-loudness](https://github.com/Jarsky/plex-loudness) fills in Plex's loudness data with FFmpeg, on one or several machines. [T4][t4]
- Small BIF CLIs: [entrez/bifgen](https://github.com/entrez/bifgen), [amankumarsingh77/bif-generator](https://github.com/amankumarsingh77/bif-generator), shell scripts such as [this gist](https://gist.github.com/Voldrix/a66cb5c66dfae00e3f1e931e7a368adf), and [Roku's biftool](https://developer.roku.com/dev/docs/bif-file-creation). They work on the video you pass them. None has a GPU decode path, and none knows where a media server expects the file.
- Jellyscrub, the Jellyfin plugin that trickplay replaced, is not maintained after Jellyfin 10.9.0. [J5][j5]

## Sources

All checked on the date at the top of this page unless a line says otherwise. "User report" means a forum post or issue from a user, not a vendor statement.

- **P1.** Plex Support, [Why is Plex using lots of CPU when nothing is playing?](https://support.plex.tv/articles/201697383-why-is-plex-using-my-cpu/): "essentially requires a transcode… CPU-intensive". Plex requests for GPU generation date back to at least 2021 ([forum](https://forums.plex.tv/t/use-gpu-for-generating-video-preview-thumbnails/680852), user report). No Plex changelog entry adding GPU decode for this feature was found.
- **P2.** Plex Support, [Video Preview Thumbnails](https://support.plex.tv/articles/202197528-video-preview-thumbnails/): options are disabled, during Scheduled Tasks maintenance, or maintenance plus when new content is added. It can run "for hours or even days", and the index files add to the space Plex Media Server's data uses.
- **P3.** Plex forum, [HDR tonemapping for video thumbnails](https://forums.plex.tv/t/hdr-tonemapping-for-video-thumbnails/755821) (Plex staff reply, 2021: "Engineering hasn't yet gone back to add the tonemapping"); [feature request](https://forums.plex.tv/t/proper-color-grading-in-dolby-vision-and-hdr-preview-thumbnails/778941); [2023 report](https://forums.plex.tv/t/hdr-tone-mapping-for-video-thumbnails-on-synology-again/830582) (user report).
- **P4.** Plex Support, [What are video preview thumbnails](https://support.plex.tv/articles/201725267-what-are-video-preview-thumbnails-in-plex/): "media index files" or "BIF" index files.
- **P5.** [Plex plans](https://www.plex.tv/plans/): preview thumbnails are not listed as a Plex Pass feature.
- **P6.** Plex Support, [Advanced, Hidden Server Settings](https://support.plex.tv/articles/201105343-advanced-hidden-server-settings/) (last modified 30 September 2026): `GenerateBIFFrameInterval`, default 2 seconds, and `GenerateBIFKeyframesOnly`, on by default.
- **P7.** Plex Support, [Skip TV Show Intros](https://support.plex.tv/articles/skip-content/) (last modified 19 August 2024): detecting intros needs Plex Pass on the server admin's account, and skipping them needs it on the viewer's account or their Plex Home's admin. Intros are found by matching episodes' audio within a season.
- **P8.** Plex Support, [Credits Detection](https://support.plex.tv/articles/credits-detection/) (last modified 19 August 2024): credits on episodes and movies, with the same Plex Pass rule for personal media.
- **P9.** Plex's [announcement](https://forums.plex.tv/t/audio-enhancements-boost-dialog-normalize-loudness/942925): the setting is "already enabled by default", as **As a Scheduled Task**. The other choices are in Plex Support, [Audio Track Enhancements for Video](https://support.plex.tv/articles/audio-track-enhancements-for-video/).
- **P10.** Plex Support, [Auto-Sync Subtitles](https://support.plex.tv/articles/auto-sync-subtitles/): "never" is the default for **Generate voice activity data**, and the server analyses "the primary (first) audio stream".
- **J1.** Jellyfin source, [TrickplayOptions.cs](https://github.com/jellyfin/jellyfin/blob/master/MediaBrowser.Model/Configuration/TrickplayOptions.cs): hardware acceleration, hardware encoding and key-frame-only extraction default to off; `ProcessThreads` 1; `ProcessPriority` BelowNormal. Hardware MJPEG encoding is limited to QSV, VA-API, VideoToolbox and RKMPP ([jellyfin-web string](https://github.com/jellyfin/jellyfin-web/blob/master/src/strings/en-us.json), `LabelTrickplayAccelEncodingHelp`). Each library's options ([LibraryOptions.cs](https://github.com/jellyfin/jellyfin/blob/master/MediaBrowser.Model/Configuration/LibraryOptions.cs)) include `ExtractTrickplayImagesDuringLibraryScan` and `SaveTrickplayWithMedia`. [TrickplayManager.cs](https://github.com/jellyfin/jellyfin/blob/v12.4/Jellyfin.Server.Implementations/Trickplay/TrickplayManager.cs) in 12.4 extracts images behind a lock of one.
- **J2.** [jellyfin/jellyfin#11549](https://github.com/jellyfin/jellyfin/issues/11549).
- **J3.** [jellyfin/jellyfin#13142](https://github.com/jellyfin/jellyfin/issues/13142) (confirmed by a core developer in the thread).
- **J4.** [r/jellyfin, April 2026](https://www.reddit.com/r/jellyfin/comments/1spfb8q/trickplay_images_with_incorrect_colors_for_dolby/) (user report): green Dolby Vision trickplay on a server where tone mapping was off. A reply says to turn it on, then refresh the metadata.
- **J5.** Quoted in [HaveAGitGat/Tdarr_Plugins#362](https://github.com/HaveAGitGat/Tdarr_Plugins/issues/362).
- **J6.** Jellyfin docs, [Media segments](https://jellyfin.org/docs/general/server/metadata/media-segments/): "Media segments are provided by plugins", and an official Chapter Segments Provider plugin makes them from chapters. The [10.10.0 release post](https://jellyfin.org/posts/jellyfin-release-10.10.0/): "you will still require a plugin to create them", and the web interface supports skipping them.
- **E1.** Emby forum, [staff reply](https://emby.media/community/topic/96831-i-just-want-to-generate-the-thumbnail-previews-bif/): "We use ffmpeg to create the images, and our own code to write the bif files". On GPU decoding, an Emby developer's [2023 reply](https://emby.media/community/topic/118095-suggestion-for-bif-file-generation/): "We've done many tests with different kinds of files and these have shown that there's no benefit in using hw decoding for image extraction". The user who asked saw a clear gain on one HEVC film.
- **E2.** Emby forum, [scheduled task discussion](https://emby.media/community/topic/136433-question-about-video-preview-thumbnail-extraction-scheduled-task/) (user report).
- **E3.** [Emby Server 4.8.0.80 release notes](https://github.com/MediaBrowser/Emby.Releases/releases/tag/4.8.0.80): "Use tone mapping for image extraction". On the plugin: [MediaInfo for Emby plugin thread](https://emby.media/community/topic/108984-mediainfo-for-emby-pluginhdr-vision-atmos-dtsx/page/54/) (user report).
- **E4.** Emby forum, [rescan thumbnail images](https://emby.media/community/topic/126919-how-to-rescan-thumbnail-images-after-having-replaced-video-files/) and [where BIFs are saved](https://emby.media/community/topic/121672-how-to-stop-generating-bif-and-jpeg-file-without-turning-off-vpt/): unticking "Save video preview thumbnails into media folders" saves them to the server's metadata folder instead (user reports).
- **E5.** [Emby Premiere Feature Matrix](https://emby.media/support/articles/Premiere-Feature-Matrix.html): preview thumbnail generation is not a Premiere feature; Intro Skipping is Premiere-only.
- **E6.** Emby docs, [Intro Skip](https://emby.media/support/articles/Intro-Skip.html): "Requires Emby Server 4.7 or later and an Emby Premiere subscription". Detection runs per TV season and needs at least two episodes.
- **E7.** [Emby Server 4.11.0.27 beta release notes](https://github.com/MediaBrowser/Emby.Releases/releases/tag/4.11.0.27), 18 December 2026: "Support credits detection".
- **T1 to T4.** The README of each project: [Intro Skipper](https://github.com/intro-skipper/intro-skipper#readme), [EmbyCredits](https://github.com/yocksers/EmbyCredits#readme), [TheIntroDB for Emby](https://github.com/TheIntroDB/emby-plugin#readme) and [plex-loudness](https://github.com/Jarsky/plex-loudness#readme).

This app's own behaviour is documented in [Getting started](getting-started.md), the [Multi-server guide](multi-server.md) and [HDR & Dolby Vision](guides.md#hdr--dolby-vision).

[p1]: https://support.plex.tv/articles/201697383-why-is-plex-using-my-cpu/
[p2]: https://support.plex.tv/articles/202197528-video-preview-thumbnails/
[p3]: https://forums.plex.tv/t/hdr-tonemapping-for-video-thumbnails/755821
[p4]: https://support.plex.tv/articles/201725267-what-are-video-preview-thumbnails-in-plex/
[p5]: https://www.plex.tv/plans/
[p6]: https://support.plex.tv/articles/201105343-advanced-hidden-server-settings/
[p7]: https://support.plex.tv/articles/skip-content/
[p8]: https://support.plex.tv/articles/credits-detection/
[p9]: https://forums.plex.tv/t/audio-enhancements-boost-dialog-normalize-loudness/942925
[p10]: https://support.plex.tv/articles/auto-sync-subtitles/
[j1]: https://github.com/jellyfin/jellyfin/blob/master/MediaBrowser.Model/Configuration/TrickplayOptions.cs
[j2]: https://github.com/jellyfin/jellyfin/issues/11549
[j3]: https://github.com/jellyfin/jellyfin/issues/13142
[j4]: https://www.reddit.com/r/jellyfin/comments/1spfb8q/trickplay_images_with_incorrect_colors_for_dolby/
[j5]: https://github.com/HaveAGitGat/Tdarr_Plugins/issues/362
[j6]: https://jellyfin.org/docs/general/server/metadata/media-segments/
[e1]: https://emby.media/community/topic/96831-i-just-want-to-generate-the-thumbnail-previews-bif/
[e2]: https://emby.media/community/topic/136433-question-about-video-preview-thumbnail-extraction-scheduled-task/
[e3]: https://github.com/MediaBrowser/Emby.Releases/releases/tag/4.8.0.80
[e4]: https://emby.media/community/topic/126919-how-to-rescan-thumbnail-images-after-having-replaced-video-files/
[e5]: https://emby.media/support/articles/Premiere-Feature-Matrix.html
[e6]: https://emby.media/support/articles/Intro-Skip.html
[e7]: https://github.com/MediaBrowser/Emby.Releases/releases/tag/4.11.0.27
[t1]: https://github.com/intro-skipper/intro-skipper#readme
[t2]: https://github.com/yocksers/EmbyCredits#readme
[t3]: https://github.com/TheIntroDB/emby-plugin#readme
[t4]: https://github.com/Jarsky/plex-loudness#readme
