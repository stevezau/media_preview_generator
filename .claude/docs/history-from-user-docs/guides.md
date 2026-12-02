# History and design notes moved out of docs/guides.md

Moved verbatim from `docs/guides.md` (as of commit HEAD before the slop rewrite). Each block names the source
heading and the original line range. Nothing here is current user documentation.

## Web Interface > Setup Wizard (lines 55-56)

~~~~text
Reopening an unfinished setup resumes at the saved step and server. Saved path choices return; unsaved field edits do
not.
~~~~

## Web Interface > Dashboard (note after the job-priority NOTE) (lines 96-107)

~~~~text
Among eligible pending jobs, start-up follows priority, then creation time, including after a restart.
Jobs held by a pause, an unfinished dependency, or a retry timer let other eligible jobs pass.
Change a job's priority from the **Priority** menu in its queue row. This reorders a waiting job and doesn't
interrupt files already processing.

A job whose type has no open worker (every compatible worker group disabled or outside its hours) waits for one
without taking a start-up place, and eligible work of another type can pass it. A retry keeps its due time across
an app restart.

A full-library schedule keeps one unfinished job for the same selection and settings. Later ticks reuse that job
while it is queued, running, paused, waiting for workers, or retrying, and don't clear a manual pause. A finished
job or a changed selection starts a new run.
~~~~

## Web Interface > Letting new imports jump the queue (lines 156-161)

~~~~text
A schedule follows the incoming setting only while its own **Job Priority** is
**Default (from Settings)**, the value new schedules start on. Pick High,
Normal or Low to pin that schedule instead.

Set the global setting to **Normal** for strict first-come-first-served
ordering. A job you pin to High by hand can still overtake a running scan.
~~~~

## Web Interface > Job details > Pause / Resume (global) (lines 187-195)

~~~~text
- **Pause** stops all processing: no new jobs start (manual, scheduled or webhook) and the current job dispatches nothing new. Files already mid-process stop where they are and carry on when you resume. Nothing is killed or lost.
- **Resume** clears your manual global pause. A [global pause schedule](#global-pause-schedule) window can still hold processing until it ends.
- The global control sits in the **Workers** header, beside **Manage groups**. **Pause** shows while there is work to hold; **Resume** shows whenever processing is paused. The state survives restarts.
- Each pending or running job has its own **Pause** and **Resume**, including Previews, Intro & Credits and loudness.
  Pausing one job does not pause other jobs. Manual and schedule holds are independent: resuming by hand cannot
  clear a schedule stop, and a schedule start cannot clear a manual pause. Global **Resume** does not
  resume a job you paused on its own.
- A Previews job you pause by hand lets its running files finish and starts no new ones. **Resume** carries on.
  A schedule stop time or the global pause still stops the running files where they are.
~~~~

## Web Interface > Scheduling > Built-in jobs (lines 212-212)

~~~~text
- **Library Health check** counts what every library still needs, by default at 03:00. After it, it starts a low-priority **catch-up job** for each Plex library with 500 files or fewer still to do. You can change its time, turn the daily check off, and turn the catch-up jobs off. The 500 limit is fixed. Catch-up jobs show "Library Health" as their source in the job list. **Check now** on the Library Health page works even when the daily check is off.
~~~~

## Web Interface > Scheduling (lines 215-215)

~~~~text
`/schedules` and `/webhooks` still work: they redirect to the Schedules and Triggers tabs of `/automation`.
~~~~

## Web Interface > Plex chapter thumbnails (lines 354-378)

~~~~text
If chapter seeking stalls or a check finds a damaged Matroska seek index, the app first tries to recover
missing chapter images from its own scrubber previews. That needs the app's journal to match the
current source fingerprint; a BIF Plex made without that journal isn't used.
The chosen frame must fall inside the chapter, within five seconds of its start. Recovered images
are lower resolution; the result says so, and the saved chapter manifest records their original dimensions and
timestamps. The app never repairs, remuxes or rewrites the source video.

Once a stalled or corrupt seek triggers recovery, the rest of that source's chapter work uses recovery instead of
waiting on FFmpeg again. A chapter extraction has a five-minute active-time limit; time spent paused doesn't count.
Completed images are kept. If no verified recovery frame exists, the file keeps a chapter failure.
A temporary stall follows the retry policy; proven container corruption isn't retried. Partial chapter sets are not
registered with Plex.

Publishing still checks the exact source and chapter snapshot in a database transaction. If only Plex's source
update timestamp changed, the app rereads once and retries after checking the source fingerprint.
Changed chapter references, timings or source identities stay conflicts; the app never overwrites a concurrent
publisher's references. **Ready** also requires Plex's API to expose the expected image references.

The Jobs page reports how many past jobs ended with chapter issues. **Review chapter warnings** opens those
saved results even though they are no longer in **Unfinished**. This is a history count, not a sign the files
are broken today. A completed job with warnings can have working scrubber previews and incomplete chapters.
Its details offer **Re-run job**, which starts a new job with the original full selection and settings and keeps
the old result. It isn't limited to failed files. **Retry now** applies only while a retry is pending.
Plex's normal file checks can rewrite chapter image references even when its own generation is set to **Never**.
A later Previews job reconciles those references without decoding images again.
~~~~

## Web Interface > Plex chapter thumbnails (lines 384-386)

~~~~text
On the first enabled run, chapter images Plex made earlier are rebuilt once, because the app has no saved source
fingerprint proving they match the current video. The replacements use Plex's existing chapter times; chapter
rows and other marker types are kept. Current scrubber previews are reused.
~~~~

## Web Interface > Automatic GPU -> CPU Fallback > Speeding up full-library scans on big libraries (lines 420-435)

~~~~text
#### Speeding up full-library scans on big libraries

A full scan first checks every file for an existing preview, then generates
only the missing ones. The two steps have separate limits:

- **Worker groups** cap how many previews generate at once (heavy FFmpeg and
  GPU work). Match these to your hardware.
- **Library Scanning → Files checked at once** (`scan_workers`) caps how
  many files the existence check handles in parallel. This is light disk
  I/O with no FFmpeg or GPU load.

On a large, mostly complete library the check can dominate. Leave
**Files checked at once** on **Auto** for most setups. Raise it if the
checking phase is slow on fast storage, or lower it if a single
spinning HDD thrashes. It never starts more FFmpeg processes; your worker
counts govern those.
~~~~

## Web Interface > Inspector (lines 466-466)

~~~~text
  file rows opens the Inspector on that file. The old `/bif-viewer` address redirects here.
~~~~

## Web Interface > Inspector (Exact frames) (lines 490-495)

~~~~text
**Exact frames.** Preview frames are 2 to 10 seconds apart, too coarse to place an edge, so Adjust and **Needs your
check** read frames one second apart straight from the video. Only a file the app already knows is read (one in a
server's library that Intro & Credits has seen, or that a server lists). ffmpeg runs on the CPU at low priority, at
most two reads at a time, each stopping after 30 seconds. HDR10 and HLG frames are tone-mapped like the previews;
Dolby Vision Profile 5 frames aren't, so their colours look off. The frames are kept in a size-capped folder under the
system temp folder. Nothing is written next to your media.
~~~~

## Web Interface > Library health (lines 530-535)

~~~~text
- **"N show in Plex after its maintenance window."** Asking Plex to show a new preview also starts every Plex job set
  to "As a scheduled task": intro markers, credits markers, loudness analysis, voice activity detection and chapter
  thumbnails. So the app waits for Plex's maintenance window (Plex Settings → Scheduled Tasks) and asks then. Nothing
  to fix. To see new previews within a minute, set those jobs to "As a scheduled task and when media is added";
  Setup Health offers the change. A server this app makes chapter thumbnails for is asked straight away, because
  those need Plex to re-read the file first.
~~~~

## Web Interface > Production Server (lines 539-539)

~~~~text
The Docker image runs the web interface; there's nothing to configure. The dashboard updates live over WebSocket. To run the app outside Docker, or to see how the container is wired (gunicorn settings, WebSocket transport), read [CONTRIBUTING.md → Architecture](https://github.com/stevezau/media_preview_generator/blob/dev/CONTRIBUTING.md#architecture).
~~~~

## Web Interface > Authentication (lines 612-623)

~~~~text
4. **Token masking:** logs show only the last 4 characters of a token.
5. **Server secrets:** a media server token, API key or password inside an error (a request's URL, say) shows as
   `****` in this app's log lines (tracebacks included), a job's error and log, and the Files panel.
6. **Protection from other sites:** while you're signed in, every change the browser makes (saving settings,
   starting or cancelling a job, editing a server) carries a security token only this app's pages know, so a page on
   another site can't make those changes for you. If a button says the page's security token is
   out of date, reload the page. Webhooks use the webhook secret instead. A script must send the API
   token in a header on every request, as below: signing in once with `POST /api/auth/login` and reusing the cookie
   doesn't work for changes. See [Reference — Authentication](reference.md#authentication).
7. **Signing out:** **Logout** signs out this browser only. Other browsers stay signed in, even after you change the
   token. To sign every browser out, delete `flask_secret.key` from the config folder (or change `FLASK_SECRET_KEY`,
   if you set it) and restart the container (see [Reference — Authentication](reference.md#authentication)).
~~~~

## Remote nodes (roles) (lines 656-657)

~~~~text
- **Plex database:** runs where Plex runs (Linux or Windows) and opens Plex's database for Intro & Credits, chapter
  thumbnails, loudness and Library Health counts. It replaces the Plex marker agent.
~~~~

## Remote nodes > Updating a node (lines 718-721)

~~~~text
An install from before nodes has no `/config` volume. Add `-v plex-db-node-config:/config` (or the compose file's
`volumes:` line) when you update, or it writes no loudness. On Windows, download `PlexDbNode-windows.zip` from the
newest [Plex database node release](https://github.com/stevezau/media_preview_generator/releases) and run its
`install.ps1` again with the options you installed with (`-Port`, `-PlexConfigDir`). The key stays.
~~~~

## Remote nodes > Plex on another machine (lines 739-739)

~~~~text
marker agent from before nodes moves to the Nodes page on upgrade and keeps working.
~~~~

## Remote nodes > A node behind a reverse proxy (lines 772-776)

~~~~text
If the node's https certificate is your own (self-signed, or from your own certificate authority), the app has to
trust it. Put a file in the app's container that holds the usual public authorities plus yours (for example your
host's `/etc/ssl/certs/ca-certificates.crt` with your certificate added at the end) and set `REQUESTS_CA_BUNDLE` to
its path. It replaces the app's built-in list for every https connection, Plex, Emby and Jellyfin included, so keep
the public authorities in it.
~~~~

## Webhook Integration > How It Works (lines 790-793)

~~~~text
3. Each accepted new file resets the timer using the URL's `delay` parameter, or the global delay if omitted. A batch becomes ready when that wait expires or it reaches its maximum age, whichever comes first. The maximum age is **10 minutes**, extended to the longest delay accepted into the batch if that exceeds 10 minutes, measured from its first file. Files arriving once that limit is reached start the next batch. Processing also waits for an available worker and honors the global pause.
4. The delay matters because **your media server needs time to add the new file to its library**. Process too soon and the file may not be indexed yet, so the job can fail or skip it. Files not yet indexed are retried on a backoff (1 m → 2 m → 5 m → 15 m → 60 m by default; **Settings → Processing options → Retry policy** sets the count and scales the waits). Once the retries run out, the job says the file wasn't indexed after that many retries, and the next scheduled scan picks it up. See [Slow-backoff retry queue](multi-server.md#slow-backoff-retry-queue).
5. When the timer fires, the app finds every configured server that owns each queued path, processes the file once, and publishes to each server in its native format: Plex BIF bundle, Emby sidecar BIF, Jellyfin trickplay tiles. Items that already have a fresh preview are skipped.
6. A file already replaced by a newer one when its job runs isn't retried. This happens when Sonarr or Radarr imports the same episode or movie again under a new name, in the same folder or in that folder on another disk of the same library. The Files panel shows **Gone from disk**, in preview and Intro & Credits jobs alike, and the newer file is processed on its own. Any other missing file is retried as usual.
~~~~

## Webhook Integration > Set a delay per webhook URL (lines 849-853)

~~~~text
`/incoming` and `/server/<server_id>` keep one job per resolved file version, each with its own deadline. The wait starts when the job is queued, after any media-server lookup needed to resolve the item. Later notifications don't extend another job's wait, and ignored duplicates create no job. Use `delay=1` for the shortest wait.

On the source-specific `/radarr`, `/sonarr`, `/sportarr`, `/custom` and legacy `/plex` URLs, the latest accepted new file sets the wait for its whole source and server batch, up to the batch's maximum age. That age is the greater of 10 minutes and the longest delay accepted into the batch, measured from its first file. So `delay=3600` allows a full hour for a new batch without letting later imports postpone it forever. Files joining near the age limit can get less than the full delay. If requests in one batch use different delays, the latest one sets the timer, so keep the URL consistent. Duplicate notifications don't reset the timer.

This sets the initial wait only. Automatic retries keep their own backoff, and manual **Reprocess** skips the initial wait. Pending webhook jobs keep their deadline across a restart when automatic job recovery is on. Media-server scan requests still happen when each import arrives.
~~~~

## Webhook Integration > Batching and the delay (lines 968-970)

~~~~text
**Example:** Sonarr imports 10 episodes over 30 seconds with a 60s delay. The timer resets as each episode arrives. One job runs 60 seconds after the *last* episode and processes all 10 files. A file that arrives at 59 seconds joins this batch, which then runs 60 seconds after it, so Plex has time to index it.

**Example (long import):** With the default 60s delay, Sonarr imports 300 episodes, one every 10 seconds (50 minutes in all). The batch runs 10 minutes after its first episode with the roughly 60 episodes it has by then, and the next episode opens a new batch. A file that joined just before the 10 minutes were up gets less than the full delay. If the server hasn't indexed it yet, it's retried.
~~~~

## Auto-trigger from Plex > Option B - Recently Added scanner (lines 1020-1020)

~~~~text
The scanner keeps no "last seen" timestamp. Every run it asks Plex for items added within the lookback window and queues them, and the existing preview check skips anything already done.
~~~~

## Intro & Credits > Sources and the publish rule (table cells) (lines 1062-1067)

~~~~text
| Chapters inside the file | Free, exact when present. On a TV episode (a file whose name has a season and an episode number) a chapter named `Ending` counts as credits, since anime names its ending that way; on a movie it doesn't, because there it is usually the last scene. `End` alone never counts. An intro chapter much longer than the rest of the season's (more than twice their median length and more than 30 s longer than it, with at least 2 other episodes carrying one) doesn't decide alone: another source that isn't a server's own marker has to agree. |
| TheIntroDB | Optional **API key** (masked once saved). Works without one (500 lookups/day); your own free key raises that. Off by default; see the note below. |
| IntroDB.app | No key needed, TV only. |
| SkipDB | Free, only counts an answer matched to your file's own length, and only once another source agrees with it. |
| Matching audio across a season | TV intros. Finds the theme tune a season's episodes share, and publishes an intro by itself when nothing else answers — a show no online database has still gets intros. The online sources are still asked on their usual schedule (one with no entry again after 14 to 28 days). A server's own marker doesn't count as a second source for it, since a server's intro detection matches audio too. An online intro of the same length (within 5 s) that starts more than 15 s away from season audio's, with nothing else agreeing with it, was timed on another release of the episode (one with a different cold open, say), so it is set aside. Needs an ffmpeg with chromaprint, which the amd64 Docker image has; elsewhere Settings shows **Not available** and why. CPU, about 2 s per episode, on the worker that runs the file. See [Season audio and weekly releases](#season-audio-and-weekly-releases). |
| On-screen credit text | Finds where the credit roll starts from text on screen in the last 15 minutes of a movie (7.5 of an episode, or the window you set under Advanced), and stops the skip at the last credit when a scene follows the roll (Emby skips to the end of the file). Text that stays in one place through the story (a channel logo, a score bug, a ticker) is ignored, and a file with text on screen through most of its ending (a burnt-in timecode, say) still gets no answer, and a show with burned-in captions through its story may get none when the credits run over story footage. Credits already running when those last minutes begin are still found, by reading 2 more minutes back. Credits that start in the first 30 seconds of those minutes right after a scene, or more than 1½ minutes before them, get no answer. It publishes credits on its own. On TV recordings with a channel logo or other on-screen graphics it is about as accurate as Plex's own credits detection, not better: on its own it can skip into the story, and it can put credits on sports broadcasts, which have none (sports libraries are left out of Intro & Credits unless you tick them). Runs where the worker runs, as previews do: a GPU worker uses its GPU when a quick self-test shows it finds the same text as the CPU, and a CPU worker uses the CPU (about 10–30 s per file; 4K without a GPU up to about 2 min). A file where every frame is a keyframe (ProRes, DNxHD, MJPEG, all-intra H.264) is checked for text one frame every 2 seconds at the end; its whole ending is still read from disk, so a very high-bitrate one on a slow network share can still time out. It is then left alone for a day unless it changes or you Re-detect it. A file that stops before the length it says it has (a download cut short) has no ending to read: the job log says so, and it isn't read again until it changes. |
~~~~

## Intro & Credits > Sources and the publish rule (How it decides) (lines 1070-1124)

~~~~text
**How it decides** (**See how decisions are made** in Settings says the same).
Every file goes through the same steps, and each marker type is decided on its own, so one can be sent when the
other isn't found:

- **Agreement.** Two answers agree when their intro ends are within 5 s, or their credits starts within 10 s. When
  sources agree, the one higher in your order supplies the times. Once a type is settled by anything other than
  chapters alone or season audio alone, the sources after it are skipped as "not needed"; your servers' own
  markers are always read.

- **Chapters** in the file decide on their own, unless two other independent sources agree on something different,
  or an intro chapter is much longer than the rest of its season's (then one other source has to agree). When SkipDB's credits disagree with a credits chapter, the on-screen credit text is read
  in the same run: if it agrees with SkipDB, those two decide, starting where the credit text does; if not, the chapter
  stands. The credit text also reads every file whose credits a chapter decided: when the chapter is off the credit roll
  (inside it, or on the story before it), the skip starts at the first credit text the frames show and still ends where
  the chapter does. When an online answer ends an intro inside an intro chapter, the episode waits for season audio: if
  season audio agrees with the online answer, those two decide.
- **When sources agree on credits**, the start comes from the first of them in your order, except that on-screen
  credit text supplies the start when it is more than 5 s from that one's: the online databases were timed on other
  releases.
- **An online database's answer** is published once an independent source agrees with it: on-screen credit text,
  season audio, another database, or a server's own marker. IntroDB and TheIntroDB count as one, because IntroDB's data
  looks partly copied. Their credits may end up to 5 s past the end of your file (they were timed on a slightly longer
  release); the skip then stops at the end of the file.
- **A single answer** decides alone only when it checks *your* file's own cut: on-screen credit text (credits) or season
  audio (intros, so a show no online database has still gets them). A lone IntroDB or TheIntroDB answer never
  publishes, because neither knows which cut of the file you have. Nor does a lone SkipDB answer: matching your file's
  length finds the right cut but not the right edges (its credits often start minutes before the real credit roll, and
  some of its intros cover only part of the title sequence). The previous season's audio (a season's first episode)
  never publishes alone.
- **Nothing found:** no source answered, the answers didn't clear the bar above, or every answer failed the sanity
  checks: an intro starting after 35% of the file or running to its end, or credits starting before the last 25%.
  If it can't confirm an intro or credits from the file itself, it writes nothing for that type; the file's other
  marker type is still sent, and you can add or adjust one in the Inspector.
- **Sending.** Each server gets the decided markers. With **Keep Plex's** or **Keep Emby's** on, that server's own
  marker of a type stays unless it's impossible for the file (outside it, or under 3 s).

Markers already on a Plex, Jellyfin or Emby server only *confirm* another source. They never publish on their own,
and they can only **shorten** a skip (a later intro start, an earlier credits end), never lengthen one. This is
deliberate: a crowd-sourced answer that runs to the very end of the file must not swallow a scene after the
credits that the server's own marker correctly stops before. Once credits are decided, a server's own detected
markers can also move the credits start later — when none of them already covers the decided start and one starts
more than 10 seconds later — so an "End Credits" chapter placed on the last shot of the story doesn't skip that shot;
the Inspector then says "Shortened to Plex's own credits start". Intro ends are never moved this way. A Jellyfin or
Emby server's markers imported by its own intro-database plugin (e.g. an AniSkip importer) never do that and
don't count as an independent second opinion — they join the online-database group instead of adding a vote of their
own. AniSkip itself is not a source: its intros often match IntroDB's almost exactly, and nothing in the library carries
the id it needs. Plex keeps one marker set per item, so when a Plex item has another version whose length differs from this
file's by more than 2 seconds (or the lengths can't be read), that server's markers aren't used for this file at all.
Emby keeps each version's markers apart (see [Emby](#emby-the-media-preview-bridge-for-emby-plugin)), so its
markers are read only from the file's own version and no such check applies. Season audio and a server's own marker never confirm each
other: another source has to agree. Markers this app wrote itself never count as a server's own on Jellyfin, or on
Emby while its Bridge plugin is still installed: it asks its own plugin there which markers are its. Plex records no
author, so if you lose or reset the app's config folder, or remove and add the Plex server again, markers it wrote to
Plex before that read back as Plex's own for those files. They never publish a marker by themselves, but they can
make one shorter than it should be, be the second opinion that publishes one, or keep one from being written.
~~~~

## Intro & Credits > Sources and the publish rule (Advanced: Where to look for credits) (lines 1129-1141)

~~~~text
**Advanced → Where to look for credits** (collapsed by default) sets how far from the end of a file the on-screen
credit text is searched for, separately for **TV episodes** and **Movies**. Each is **Automatic** (the last 7½
minutes of an episode, the last 15 minutes of a movie or of a file that isn't recognised as an episode) or 5, 10, 15,
20 or 30 minutes. Automatic fits nearly every library: raise a window only if credits are being missed because they
start earlier than it reaches. When the credits are already rolling where the window begins, the search follows them
back two minutes at a time until it finds where they start, but only as far as a start could still be used: the last
quarter of the file, and for a movie 15 minutes from the end (or your movie window, if that is longer). The first two
minutes before the window are always read when the credits fill its start; on Automatic a movie is never read further
back than that. A file that isn't recognised as an episode or a movie gets the movie window but not the 15-minute
limit, so for it the last quarter is the limit. A window that covers your credits is still the surer choice. It never
spends longer on this than the ten minutes a single decode is allowed; a file that runs out of that time (a slow or
stalled network share) is tried again the next day. A longer window takes longer to decode for every file, and a window you choose also lets credits start that early: without it a start earlier than the last quarter of the file, or (for a movie window above 15 minutes) more than 15 minutes from the end, would be found and then refused. It never lets credits start before the middle of the file. Changing it reads files
again on the new window (files you leave on Automatic are not read again). Locked markers are unaffected.
~~~~

## Intro & Credits > Sources and the publish rule (TheIntroDB) (lines 1143-1143)

~~~~text
**TheIntroDB** is used without the site's written permission (its terms restrict server-side use). It's off by
~~~~

## Intro & Credits > Sources and the publish rule (TheIntroDB pause, online re-checks) (lines 1154-1170)

~~~~text
To keep the daily lookups for shows TheIntroDB knows, a show it has no entry for (talk shows, for example) is left
alone for 7 days once 3 of its episodes came back with nothing, while no episode of the show has an answer from it
(one saved by an earlier run counts). The 7 days run from then: a new episode that comes back with nothing meanwhile
doesn't add to them. After them the show's episodes are asked again, older ones due their re-check included, and it
takes 3 more with nothing to leave it alone again. The log says so once per pause, at INFO: "TheIntroDB has no entry
for 3 or more episodes of \<show\> …; its episodes aren't looked up there until \<date\>". **Re-detect** in the Inspector
always asks.

**How often the online databases are asked again.** A database that had no entry for a file is asked again once that
answer is 14 to 28 days old (fixed per file, so a big first run's answers don't all come due in the same job), by the
next job that includes the file. A lookup that has to wait for a database's rate limit
waits only while the job is checking the file, never on a GPU or CPU worker: there it says "unavailable (blocked)" and
the next job asks. For regular re-checks, create a schedule with **Intro & Credits** ticked under **Schedules**, choose the
libraries, and set its cron expression (for example, `0 3 * * sun` for Sundays at 03:00 in the schedule's timezone).
Each run reuses saved answers that are still current and asks online sources again when their answers are due.
The app no longer creates a weekly online re-check or a daily TheIntroDB recheck itself. Use your own schedule for
recurring checks. Jobs already queued stay in the queue and can be cancelled there.
~~~~

## Intro & Credits > Sources and the publish rule (after an update, replaced files) (lines 1172-1186)

~~~~text
**After an update that improves a detector or changes marker rules.** Files use the new detectors and rules
when your next manual or scheduled **Find markers** job includes them. Create a schedule for the libraries you want
to revisit, or run Find markers after updating. Startup creates no upgrade jobs. Locked markers stay unchanged. Saved answers are reused when
current, and older detector answers are refreshed. A marker already on your servers that the new rules
alone would leave out stays until a new or changed answer disagrees with it; the log says "kept: published before a
rule change". New files use the current rules.

**When a file is replaced.** A Sonarr or Radarr upgrade, or a transcode, can leave out what decided a marker (the
new release has no chapters, say). When the new file is the same length as the one it replaced (within a second) and
no source finds anything for a marker type in it, the marker you had keeps its place, as Plex's own markers do; the
job log says "from the file it replaced". Anything the new file's own sources find is used instead, and a file of
another length is decided from scratch. A marker that only
season audio or on-screen credit text found isn't kept when a newer version of that same check, from an update, read
the new file and found nothing there: the update passed the old answer over. The same version finding nothing on the
new file keeps it, since another release of the episode can sound or look different enough.
~~~~

## Intro & Credits > Season audio and weekly releases (lines 1197-1248)

~~~~text
### Season audio and weekly releases

Season audio compares an episode with the other episodes of its season on disk: the video files in the same folder
with the same season number in their names (in a folder holding more than 40 of them, the 40 nearest by episode
number). When a library spans several disks and a show's season is split across them, the show's folders for that
season on every disk of the library count as one season, in matching and in the Season view. The same show is told by
the id in its folder name (`{tvdb-…}`, else `{tmdb-…}`, else `{imdb-…}`), or by the folder name when there's none. While
a disk of the season can't be read, season audio waits for it rather than deciding the season without it. The first
episode of a season a job checks fingerprints every member that has no fingerprint yet, on a worker (once per file; a
replaced file is fingerprinted again). The rest of the season then matches from those saved
fingerprints, normally without taking a worker. An episode ffmpeg can't fingerprint (damaged audio, a network read that
stalls) is left out of the other episodes' matching for a day while the file stays unchanged; its own check and a
re-detect still try it.

A channel logo at the very start, or music under the cold open, repeats in every episode just like the theme does, so
season audio passes over such a stretch: one in the first 2 seconds must last at least 10 seconds, every one needs
about 8 seconds where the episodes' audio matches closely (except one starting after the first 2 seconds that lasts
30 seconds or more, or one after the first 30 seconds that lasts 10 seconds or more and that at least 2 other episodes
share: a theme under dialogue matches only in patches), and one starting in the first 30 seconds must end on the same
picture in the episodes it repeats in. An online database's intro that starts in the first 2 seconds and lasts under 10
seconds (a streaming service's logo) is ignored for the same reason, and so is a server plugin's copy of one. That
check decodes 3 seconds of video from the episode and two others once,
on a worker (its GPU when it has one), and saves the answer. A show whose title card after the cold open lasts only a
few seconds gets no intro, as with Plex's own detection. A season whose opening changes partway (an anime's second
cour) gets both, and a bumper at the start of every file (a streaming service's anniversary spot) gives way to the
title sequence after the cold open. An intro still playing where the fingerprinted part of the file ends (the first
15 minutes at most) is left out rather than cut short. After updating, one job decides every intro that came from
season audio again (a locked one is left alone) and takes any that no longer holds off your servers.

A season can mix releases that play at slightly different speeds: European broadcasts and some web releases play the
whole episode a little faster than the film release. Season audio notices this, matches those episodes at the speed
of the rest of the season, then gives their intro in their own time. It listens rather than trusting the frame rate:
a release that only changed its frame rate, with its sound as it was, is matched as it plays. Online databases' times come from whichever
release their users timed, so on such a file they are read at the file's speed only when that is what makes them
agree with the file's own evidence. The published times are always the file's own.

Saved fingerprints take up to about 28 KB per episode. When an Intro & Credits job completes (except Season, retry and
verify jobs), a cleanup starts in the background, at most once an hour. It looks for up to 2,000 fingerprinted files on
disk, for at most a minute, and clears the fingerprints of files that are gone (renamed by an upgrade, or deleted) while
their folder is still there; the next cleanup goes on where it stopped. A file whose folder is missing, as in an
unmounted library, keeps its fingerprint until the file has been marked missing for 30 days. The app log (not the
job's log) says how many were cleared, and warns (at most every 10 minutes) when a cleanup is still waiting on a
stalled network share.

An episode with no other episode of its season on disk yet (a new season's first weekly release) is compared with the
previous season's first 4 episodes that are already fingerprinted, when its folder is named like a season (`Season 2`
next to `Season 1`). That answer never publishes on its own, and it isn't a second opinion for season audio (it's the same method on the same show). The Inspector shows it as **Previous season audio**.

When a new episode arrives, the season's earlier episodes may now be decided differently: their audio answer can
change, or the new episode's intro chapter changes what counts as normal for the season. Those earlier episodes
are refreshed when your next manual or scheduled **Find markers** run includes them. Choose the season's library
in a schedule to revisit it regularly; no additional Season job is created automatically.
~~~~

## Intro & Credits > Adjusting, adding and locking markers (save limits) (lines 1276-1284)

~~~~text
A save is one web request, so it is bounded. Your times are saved and locked before any server is contacted, so a
server that fails can't lose your edit. Each call to a server waits at most 8 seconds, and Plex's database waits at most
8 seconds for its locks. A server the request hasn't started on within 25 seconds isn't started: its row says
"Couldn't publish to this server in time; the next Intro & Credits run publishes it". These are per-call limits and a
start gate, not a cap on the whole request, so a server already under way can take a few times 8 seconds. If an
Intro & Credits job is running on the same file, the row says "Intro & Credits is running for this file; the next run
publishes your marker". Whenever a server's row comes back waiting or failed, the save queues that next run right
away: a High-priority Intro & Credits job for the file that sends your markers (it doesn't detect again), and retries
a server that hasn't added the file to its library yet. Saving again before it starts reuses it.
~~~~

## Intro & Credits > Plex: writing straight into Plex's database (lines 1305-1358)

~~~~text
Plex has no API or plugin system for markers, so this app writes them into Plex's own SQLite database, where Plex stores
its own. Plex doesn't support this, so it's **opt-in, with a one-time confirmation** the
first time you turn it on for a Plex server:

- **The app must run on the same machine as Plex, or you run a Plex database node next to Plex.** SQLite's write
  mode (WAL) doesn't work over a network filesystem, so a network-mounted database stays read-only. See
  [Plex on another machine](#plex-on-another-machine-the-plex-database-node).
- **Map Plex's config folder into both containers from the identical host path.** On unRAID, don't mix
  `/mnt/user` and `/mnt/cache` between the two containers. Both reach the same files, but the app proves it shares
  Plex's machine only if both open the database through the exact same path.
- **Plex Pass is needed on the server and for viewers** (or their Plex Home). Without it Plex hides all markers,
  even ones already in its database.
- If Plex's own detection re-analyzes an item, it can replace our markers with its own. The next Intro & Credits job
  that checks the file notices (see [Checking the servers still show them](#checking-the-servers-still-show-them)):
  with **"When Plex has its own markers" → "Use ours"** (the default) it writes ours again; with
  **"Keep Plex's"** it leaves Plex's markers of that type, and the file's row says so, e.g. **"Keeping Plex's
  credits"** or **"1 marker(s); keeping Plex's credits"**. This is decided per type: Plex's intro can be kept while
  our credits are still written. Once kept, no job touches Plex's markers of that type — not a forced **Re-detect**,
  not a run after a failed or skipped attempt, not another version of the item — until you switch the server to
  **Use ours** (the next job writes ours) or Plex no longer has markers of that type (then ours are written
  again). Markers that are simply gone are written again either way. A file Plex already has its own markers of a
  type for isn't read again for that type (no credit-text or season-audio pass), as long as every server the file's
  markers go to keeps its own and shows one: the row says **"Keeping Plex's credits"** and the Inspector **"Kept
  Plex's own marker"**. **Check servers** still watches that marker: once Plex no longer has it, or the server is
  switched to **Use ours**, it runs the file, which then reads it and writes ours.
- **Keep Plex's** only keeps Plex's markers of a type that can be right for the file. When every one of them is
  impossible — it starts or ends after the file does, or has no length — Plex hasn't really processed the file: the
  file is read for that type and ours are written. Where on the file Plex put a marker is never second-guessed.
- Plex keeps an item's markers when its file is replaced (a Sonarr or Radarr upgrade, say), so they can be the old
  file's. A type counts as **made for an earlier file** when Plex's database has no record of detecting it on the file
  it has now and its markers are older than that file. Such a type doesn't stop the file being read, and Plex's marker
  isn't used as a second opinion. When the file gives an answer, ours replaces Plex's marker (row message e.g.
  "Replaced Plex's intro: it was detected for an earlier file"); when it gives none, **Keep Plex's** keeps Plex's,
  which is still the closest there is. The job log marks those markers **(made for an earlier file)**. When Plex's
  database can't tell this time (busy, or an older Plex database node), every Plex marker counts as before and the next
  run asks again.
- **Don't turn off a library's own *Intro markers* / *Credits markers* setting** (Edit library → Advanced). While
  it is off, Plex hides every skip marker of that type in the library, ours included, so nobody sees a skip button
  there. **Servers → Edit → Setup Health** shows such a library under **Must fix** with a **Turn on** button. To stop
  Plex detecting on its own, set its server-wide *Generate intro video markers* / *Generate credits video markers*
  (Settings → Library) to **Never** instead: Setup Health offers **Set server-wide to Never** for that. With **Keep
  Plex's** it doesn't suggest it. See [Setup Health](guides/previews-readiness.md#intro-credits).
- **A marker you adjust or lock in the Inspector is the exception**: it is written over Plex's own markers of that
  type even on a server set to **Keep Plex's**, and the server's row says so — *"Replaced Plex's own marker. This
  server is set to keep Plex's, but a marker you adjust always wins."* The Inspector says it before you save, too.
  Emby works the same way with **Keep Emby's**. Unlock the marker and that type goes back to the setting.
- With **"Keep Plex's"**, markers Plex already shows of a type this app has no record of writing on that item are
  kept too, unless they already match ours: Plex's own markers from before Intro & Credits was turned on, markers
  Plex filled in after this app removed its own, and markers on an
  item after the app's Intro & Credits data was reset or the Plex server was removed and added again (the app can't
  tell those from Plex's own). What's kept is remembered per Plex item in the app's `markers.db`; after such a reset
  it is worked out again from what Plex shows.
- Tested against Plex 1.43. If a Plex update changes the database's shape, the app stops writing and shows a
  message.
~~~~

## Intro & Credits > Plex on another machine: the Plex database node (lines 1364-1364)

~~~~text
(`ghcr.io/stevezau/plex-marker-agent`, formerly the Plex marker agent) or the Windows build in
~~~~

## Intro & Credits > Plex on another machine: the Plex database node (step 1) (lines 1370-1370)

~~~~text
   the key. An install from the Plex marker agent days keeps its `AGENT_TOKEN`.
~~~~

## Intro & Credits > Plex on another machine: the Plex database node (lines 1382-1382)

~~~~text
A Plex marker agent from before nodes moves to the Nodes page on upgrade and keeps working. For
~~~~

## Intro & Credits > Checking the servers still show them (lines 1445-1487)

~~~~text
### Checking the servers still show them

A server can lose or change our markers without this app doing anything: Plex's own detection replaces them, and a
server that rescans a replaced file can drop them. So before a job reports a file **Up to date** on a server, it
reads back what that server shows — Plex's marker rows for the item in its database (read-only, with the same
same-machine checks as a write), Jellyfin's served segments (one request), Emby's chapter markers (one request) —
and writes ours again when they're gone or different. If that read fails, the file stays **Up to date** for this run,
and the job finishes with a warning such as **"Couldn't check what 3 file(s) show on Home Plex"**.

**Markers written** always means the job changed what the server shows (a forced **Re-detect** that restores lost
markers included); **Up to date** means the server already showed exactly this.

After a webhook job (or its retry) publishes to a file that was replaced (same path, new file), servers often rescan
it shortly after. The job therefore queues one **Verify: …** job for those files, which waits three times the first
retry delay (at least 10 minutes; its queue row reads **"Checking again in 10 min"**) and then checks them again the
same way. It follows **Settings → Processing options → Retry policy** (none when the retry count is 0) and holds at most 500 files (the job
log says how many more wait for the next run). A verify job, and any retry it queues, never queues another verify;
its retries count on from the retries already used, and a file gone from disk by then isn't retried. Library runs
and files you picked yourself don't queue one: their replaced files may have changed long ago.

For Jellyfin and Emby, a replaced file whose markers are unchanged is always sent again when the plugin still holds
the old file's size: the plugin serves nothing for a file whose size changed (Jellyfin can still list the old
segments meanwhile).

In the Inspector, a server whose markers differ from ours shows **Will replace** or **Will add**, or **Keeps
Plex's** / **Keeps Emby's** when the server's own markers replaced ours and that server is set to keep them; the
reason names the kept types ("Keeping Plex's credits"), also next to **Will add** when another type is still
written. Another Jellyfin provider's segments next to ours don't count as a difference. The note "All versions of
this item share one set of markers" appears only on a Plex item with more than one version (a stacked file or a Plex
optimized copy isn't a version).

Every server card also says what that server shows viewers right now, e.g. **"Shows now: intro 0:41–1:12 · credits
41:48–end"** or **"Shows now: nothing"**, unless its **Will replace** lines already say it. Markers this app sent
earlier read **"our intro …"**. A Plex marker made for an earlier file at the same path (Plex keeps an item's markers
when its file is replaced) is labelled **"(made for an earlier file)"**. Only Plex's database can tell, so it is asked
briefly and read-only; when it doesn't answer in time the label is left off.

A file no Intro & Credits job has looked at yet says **"Not checked by Intro & Credits yet"** and lists what each
server already has ("Plex already has: intro 0:41–1:12 · credits 41:48–43:10"), or "No server shows intro or credits
markers for this file yet". When a server with Intro & Credits on is set to **Keep Plex's** or **Keep Emby's**, the
box says those markers stay as they are. The timeline shows them as grey, read-only bars (hatched when made for an
earlier file), drawn to the length the server reports. With no length anywhere there is no timeline, only the list.
**Re-detect** checks the file.
~~~~

## Intro & Credits > Check servers (lines 1489-1540)

~~~~text
### Check servers

The checks above only run for files a job looks at. To check everything this app has published, **Intro & Credits ·
Check servers** runs by itself by default at 04:30 whenever Intro & Credits is on for a server (skipped while processing
is paused). You can also run it now: `POST /api/markers/reconcile`. A normal Intro & Credits job already re-checks
servers for the files it covers, so Check servers is the sweep of everything. It runs at Low priority unless you pick
another. A marker you locked in the Inspector that a server didn't get (it was down or not ready when you saved)
is published again on every run until the server has it. Only one runs at a time: asking again while one is queued or
running reuses it ("A Check servers job is already queued"). **Re-run** on a finished Check servers job asks the same
way. When the job already there is paused, the message is "A Check servers job is paused. Resume or cancel it on the
dashboard." **Re-run** clears **Pause all**, as it does for any job. With Intro & Credits off on every server there's
nothing to check. Check servers schedules from earlier versions are deleted at startup, with a warning in the log.

Its tooltip says: "Checks that every server with Intro & Credits on still shows the markers this app sent, and
sends them again where they're missing or changed (unless that server is set to keep its own). Covers all servers and
libraries." In detail:

- It reads back every item whose last publish from this app succeeded, on each server with Intro & Credits on (Plex
  one item at a time, with the same same-machine checks as a write; Jellyfin and Emby one request per item), 500 items
  per step so its progress moves. Pausing the job during the read-back holds it until you resume.
- Only the files of items whose markers are gone or different, whose Plex item gained or lost a version, or that the
  server replaced with a new item go through the normal rules again (**Keep Plex's** / **Keep Emby's**, versions, the
  server switch). A server set back to **Use ours** gets ours for the types it was keeping. The Plex item's current
  versions go along too: a file that replaced the one this app published there (an upgrade that deleted the old
  file) gets its own markers on that item, and markers decided for the old file come off.
- Items whose last publish failed (Plex's database still busy after a job's retries, a server that stopped answering
  mid-write) aren't read back; their files run again 1 day after the failure, then 2, 4, 8 and 16 days after each
  retry that fails too. After 5 retries they wait for the next job that runs those files. A publish that works, or a
  new failure after one that did, starts over.
- It also re-reads a server's own markers for files with decided credits where that server had none (or its answer
  couldn't be used) and shows none of ours, since its own detection may have run since and can shorten our credits
  (see [Sources and the publish rule](#sources-and-the-publish-rule)). Every enabled server counts, with Intro &
  Credits on or not. The re-read waits until the answer is 1 day old, then 2, 4, 8 and 16 days after each re-read that
  stays empty or fails; after 5 such re-reads it stops.
- One run takes at most 500 files; the job warns "N more changed file(s) are checked on a later run", and waiting
  items take turns across runs. Whatever is still waiting is listed again next run, with one exception below.
- An item the server no longer has, with no file here that still belongs to it, is dropped from Check servers
  quietly. When a listed file's row is **Waiting** because it isn't in that server's library yet, and that server
  confirms the item is gone, the file gets one retry job, the same one any job queues for a file not in a server's
  library yet (same delay and retry count), since the server may not have added the file's new item yet. Once that
  retry is queued the item is dropped too, until this app publishes to it again. If the job is cancelled or fails
  first, or retries are off, nothing is dropped and the next run checks the file again. If the server doesn't confirm
  the item is gone, there is no retry and the file is listed again next run.
- A server that can't take markers is skipped with its reason ("Skipped Home Plex: …"). Items whose read fails get a
  warning ("Couldn't read what 3 item(s) show on Home Plex") and are read again next run. "Couldn't check Home Plex"
  means reading that server raised an error, or a Jellyfin or Emby server failed 20 reads in a row and the rest of it
  was left for the next run; "Couldn't check Home Plex: no connection to it" means there was no client for it.
- With nothing to fix it finishes at once; its log says "Every server checked still shows what this app published".
- A Check servers job that was running when the app restarted picks up where it was: it checks the files its first run
  listed, skipping those it had finished, rather than listing again. A file's recheck or retry is used up only once
  that file is actually checked, so a cancelled or interrupted run doesn't push any file's next check further out.
  The list is kept on the job only until it ends.
~~~~

## Intro & Credits > Webhook follow-ups and retries (lines 1548-1577)

~~~~text
### Webhook follow-ups and retries

A webhook queues each job its file needs when it arrives: previews, Intro & Credits and Plex loudness, each only where
that feature is on for the file's library, and none waits for another. With Previews off for the library, no preview
job is made at all. A file no library holds (often a missing path mapping) gets no job; the webhook history shows it
as ignored and the log says why, with the path mapping it likely needs. Each **Recently Added** scan also queues an Intro & Credits job for the files it finds. The
Intro & Credits job starts after the webhook delay, so the server can add the file first, and is kept across a
restart. It sends markers where previews would go: a webhook pinned to one server (`/api/webhooks/server/<id>`, or `?server_id=`), an Emby or
Jellyfin webhook, a file a Recently Added scan found on Emby or Jellyfin, or a Recently Added schedule pinned to one
server, publishes to that server only; anything else goes to every server with Intro & Credits on. It
runs at Normal priority, or at Low when incoming jobs run at Low. If a file isn't on disk yet, a server hasn't indexed it into its library yet, or Plex didn't answer
its Plex Pass check, it's retried the way preview jobs are, with the same backoff — **Settings → Processing options → Retry policy → Retry
count / Initial retry delay**. The job stays one row in the queue: **Pending**, with a **Retry 1/5** chip (5 retries
by default) and "Retry starting in …", then **Running** while the retry checks the files still waiting. Files that were already
done keep their results. The row turns **Completed** once every file is in, or **Failed** when the retries run out
with files still waiting (the Files panel lists them). **Retry now** starts the waiting retry at once. A manual job or an Inspector one
retries the same way.
A retry resolves the path Sonarr/Radarr sent again, so a file that lands on a
different disk than the first mapped one is still found. A retry batch holds at most 500 files at a time — a bigger backlog (e.g. a brand new library)
is picked up on the next run instead.

Senders report one file at a time. A file that arrives while an earlier webhook's Intro & Credits job is still
waiting joins it (up to 500 files) when it came from the same sender or is in the same season, so a season pack
becomes one Intro & Credits job rather than one per episode.

A new episode can change what the season's other episodes should get (for example, an intro chapter that looked
normal turns out far longer than the rest of the season). Other episodes wait until a manual or scheduled
**Find markers** run includes them. The app does not create additional **Season: …** jobs after a run, cancellation,
or restart. You can also use **Publish** in the Inspector's Season view to run that season explicitly. Existing
queued Season jobs remain available, but do not create another job when they finish.
~~~~

## Intro & Credits > Reading an Intro & Credits job's log (lines 1579-1676)

~~~~text
### Reading an Intro & Credits job's log

A job starts with one line saying how many files it checks and why it ran: a webhook, a Season job,
a re-check after an update, a schedule, or a Re-detect you asked for. Each step of each file is then logged as it
happens, one line each. A file opens with a line naming it and what it's checked for, and every later line of that
file starts with its title, so files checked at the same time can share the log and still be read one at a time. When
a GPU or CPU worker reads the file, the worker's own "picked up" and "completed" lines say so. This is a film whose credit
text a GPU worker read:

```
[2026-10-02 13:49:15] INFO - Intro & Credits job 524d043e started: 1 file, Plex webhook
[2026-10-02 13:49:15] INFO - Example Movie (2026): checking credits (films get credits only)
[2026-10-02 13:49:15] INFO - Example Movie (2026) · Checking chapters… none (asked now)
[2026-10-02 13:49:16] INFO - Example Movie (2026) · Checking SkipDB… no entry (asked now)
[2026-10-02 13:49:16] INFO - GPU Worker 1 (NVIDIA TITAN RTX) picked up: Example Movie (2026), checking credits (films get credits only)
[2026-10-02 13:49:16] INFO - Example Movie (2026) · Reading credit text on the GPU (NVIDIA TITAN RTX)…
[2026-10-02 13:49:21] INFO - Example Movie (2026) · Credit text: credits start at 1:33:27 (5.6 s)
[2026-10-02 13:49:21] INFO - Example Movie (2026) · Checking Plex's own markers… none (asked now)
[2026-10-02 13:49:21] INFO - Example Movie (2026) · Decided: credits 1:33:27–1:37:25 (credit text)
[2026-10-02 13:49:21] INFO - Example Movie (2026) · [Plex] Added credits 1:33:27–1:37:25
[2026-10-02 13:49:21] INFO - GPU Worker 1 (NVIDIA TITAN RTX) completed: Example Movie (2026) (success, 5.7 s)
[2026-10-02 13:49:21] INFO - Done: 1 file · 1 sent to Plex · 0 need review · 0 nothing found
```

A TV episode:

```
[2026-10-02 14:26:26] INFO - Example Show (2026) S01E04: checking intro and credits
[2026-10-02 14:26:26] INFO - Example Show (2026) S01E04 · Checking chapters… none (saved 2026-10-02)
[2026-10-02 14:26:27] INFO - Example Show (2026) S01E04 · Checking IntroDB… no entry (asked now)
[2026-10-02 14:26:27] INFO - Example Show (2026) S01E04 · Checking SkipDB… no entry (asked now)
[2026-10-02 14:26:27] INFO - Example Show (2026) S01E04 · Reading season audio on the CPU…
[2026-10-02 14:26:27] INFO - Example Show (2026) S01E04 · Season audio: intro 2:20–2:50 (same theme found in 4 of 4 episodes; 0 s)
[2026-10-02 14:26:27] INFO - Example Show (2026) S01E04 · Checking last season's audio… no match (asked now)
[2026-10-02 14:26:27] INFO - GPU Worker 1 (NVIDIA TITAN RTX) picked up: Example Show (2026) S01E04, checking intro and credits
[2026-10-02 14:26:28] INFO - Example Show (2026) S01E04 · Reading credit text on the GPU (NVIDIA TITAN RTX)…
[2026-10-02 14:26:34] INFO - Example Show (2026) S01E04 · Credit text: credits start at 24:20 (5.9 s)
[2026-10-02 14:26:34] INFO - Example Show (2026) S01E04 · Checking Plex's own markers… none (asked now)
[2026-10-02 14:26:34] INFO - Example Show (2026) S01E04 · Decided: intro 2:20–2:50 (season audio) · credits 24:20–25:00 (credit text)
[2026-10-02 14:26:34] INFO - Example Show (2026) S01E04 · [Plex] Added intro 2:20–2:50 and credits 24:20–25:00
[2026-10-02 14:26:34] INFO - GPU Worker 1 (NVIDIA TITAN RTX) completed: Example Show (2026) S01E04 (success, 6.4 s)
```

An unchanged file, checked again later, logs every line again. Each source's line says its answer was reused ("saved
2026-10-02") instead of asked, no worker is needed, and the file's last line ends "(nothing new to send)":

```
[2026-10-02 13:50:13] INFO - Example Movie (2026): checking credits (films get credits only)
[2026-10-02 13:50:13] INFO - Example Movie (2026) · Checking chapters… none (saved 2026-10-02)
[2026-10-02 13:50:13] INFO - Example Movie (2026) · Checking SkipDB… no entry (saved 2026-10-02)
[2026-10-02 13:50:13] INFO - Example Movie (2026) · Checking credit text… credits start at 1:33:27 (saved 2026-10-02)
[2026-10-02 13:50:13] INFO - Example Movie (2026) · Checking Plex's own markers… none (saved 2026-10-02)
[2026-10-02 13:50:13] INFO - Example Movie (2026) · Decided: credits 1:33:27–1:37:25 (credit text)
[2026-10-02 13:50:13] INFO - Example Movie (2026) · [Plex] Already up to date (credits 1:33:27–1:37:25)
[2026-10-02 13:50:13] INFO - Example Movie (2026) · done in 0.1 s (nothing new to send)
[2026-10-02 13:50:13] INFO - Done: 1 file · 0 sent to Plex · 0 need review · 0 nothing found · 1 already up to date
```

- A movie is named by its title on your media server, an episode by its show and `SxxEyy`.
- One "Checking …" line per source you turned on: what it answered, or why it wasn't asked ("not read (already
  decided)", "skipped (daily limit reached, resets 00:00 UTC)", "skipped (no data for this show; asked again after
  \<date\>)", "not read (every server keeps its own credits)"). A film leaves out IntroDB and season audio, which
  describe TV episodes only. An answer this job asked for says **(asked now)**; one it reused says **(saved
  \<date\>)**, the day it was last stored (by an earlier run, or while the job checked another episode of the season).
  Times are `m:ss`, or `h:mm:ss` past an hour.
- Credit text and season audio read the file itself, so they get two lines: "Reading … on the GPU (…)…" or "… on the
  CPU…" when the read starts, and the answer with how long it took when it ends.
- **Decided** gives each type and why: the chapter it came from, the sources that agree, "kept Plex's own", or "needs
  review" / "nothing found" with the reason. When the file's own frames or audio corrected a chapter or an online
  answer, it says so: "moved to the first credit card by credit text", "start from credit text", or an intro chapter
  that "runs on into the episode".
- A file with a "Credits" chapter has credit text read it too. Its line says whether the frames keep the chapter or
  move its start to the first credit card (a chapter is often a few seconds or more off, early on the last shot or
  late in the roll).
- One line per server, starting with its name: `[Plex] Added credits 1:33:27–1:37:25`, `[Plex] Replaced credits
  42:02–42:48 → 42:02–42:44`, `[Plex] Already up to date (…)`, `[Plex] Kept Plex's own credits`, `[Plex] Failed (…)`,
  `[Plex] Waiting (…)`, or `[Plex] Not in Plex's library yet (…)` (the job tries it again).
- A file that failed has its lines as warnings, with the reason.
- Credit text says so when the file stops before its stated length ("the file ends before its stated length (27:10 of
  44:02 readable)"), and when the GPU read nothing and the CPU read the ending instead ("read on the CPU after the GPU
  read nothing").
- A read that fails on a worker's GPU logs a warning with FFmpeg's own last lines, then the worker reads the file
  again on the CPU: "Credit text: couldn't be read on the GPU (the GPU's decoder hit a hardware or driver error
  (ffmpeg exited 251)). FFmpeg's last lines: …".
- Files that wait for a retry get one line: "2 file(s) not in a server's library yet; retry 1 of 5 in 60s (job
  3f2a9c1e)".
- A file a newer one replaced gets one line: "Blood Legacy (2024) S01E05: Skipped: replaced by a newer
  file (…)".

Every file gets all of these lines, whatever it did. A file whose result didn't change, and whose servers are up to
date, logs them too. A **Season: …** job (and a **TheIntroDB recheck**) additionally counts each
episode into its own season's totals, logged once every episode's lines are: "Season re-check, Brave New World S01 (3
episodes): no change, E01/E03/E04 still need review (credits from credit text only)" ("TheIntroDB recheck, Brave New
World S01 (3 episodes): no change" for a recheck), and logs each movie on its own. Every job ends with a totals line,
e.g. "Done: 12 files · 9 sent to Plex · 2 need review · 1 nothing found · TheIntroDB skipped for 3 files".

Every job log line starts with its date and time, `[YYYY-MM-DD HH:MM:SS]`, in the container's local time (its `TZ`,
or the `/etc/localtime` you mounted), the same clock as the app's own log.
~~~~

## Intro & Credits > Troubleshooting Intro & Credits (table rows) (lines 1698-1706)

~~~~text
| *(Settings)* **Matching audio across a season** shows "Not available" with a reason, e.g. "Needs an ffmpeg with the chromaprint muxer (jellyfin-ffmpeg in the amd64 image); none was found" | This container's ffmpeg has no chromaprint (the arm64 image, or a custom ffmpeg) | Use the amd64 Docker image; every other source keeps working. Saved season audio answers can't help decide an intro meanwhile: such an intro is decided from the other sources, and when they can't settle it, nothing is written |
| *(Settings)* **Matching audio across a season** shows "Not available": "ffmpeg didn't answer the check for the chromaprint muxer; it is checked again in 10 minutes" | ffmpeg timed out, couldn't start, or exited with an error when asked for its muxers (a busy or slow container start) | Nothing: jobs started meanwhile match no episodes, but saved season audio answers still count, and the check runs again after 10 minutes |
| *(Settings)* **On-screen credit text** says "Not available" with one of: "Needs ONNX Runtime and OpenCV, which the Docker image includes; they aren't installed here" · "Needs the text detection model, which the Docker image includes; it isn't at …" (or the text recognition model) · "The text detection model at … isn't the expected file" (or recognition) · "The text detection check didn't answer; it is checked again in 10 minutes" | Running outside the Docker image without the packages/model installed, a moved or corrupted model file, or the check timed out/crashed | Use the Docker image, which ships the packages and model; every other source keeps working meanwhile. The last reason clears itself — the check runs again after 10 minutes |
| Log line "Credit text detection on \<device\>: CPU (\<reason\>)" although this host has a GPU | The GPU can't run text detection in this container: the reason is e.g. "Vulkan reports no hardware GPU", "no WebGPU device is this GPU", "… GPUs have no WebGPU path in this app", "this GPU has no usable WebGPU adapter", or "WebGPU would run on llvmpipe …, a software renderer, not on this GPU" | Check the GPU is passed into the container the way previews use it. arm64 has no GPU path for credit text either way |
| Log warning "Credits on \<device\>: read on the CPU until the app restarts. In its accuracy check, the GPU got N of M test pictures wrong" (and a bell card "Credits are being read on the CPU") | This GPU read the test pictures differently from the CPU, and a credits answer mustn't depend on which device read the file | Nothing breaks; that GPU's workers read credit text on the CPU until the app restarts, and previews still use the GPU. If the log also mentions "GPU HANG", the GPU returned nothing where the CPU found text: check the host's kernel log for GPU hangs. On an Intel Tiger Lake or Alder Lake GPU, turning on GuC may fix it: add `i915.enable_guc=3` to the host's kernel options (Unraid: the `append` line of the flash drive's Syslinux config; other Linux: `options i915 enable_guc=3` in `/etc/modprobe.d/i915.conf`, then rebuild the initramfs) and reboot. When opening an issue, include the "Credit text details for a bug report" line |
| Log warning "Credits on \<device\>: the GPU crashed (…) while reading credits" (or "while starting up", or "didn't answer within … s"). This file is read on the CPU and the GPU is tried again in 5 s | Its GPU text detection crashed, hung or failed to start. That request, and the others of the next few seconds, are read on the CPU (the worker card shows the **CPU fallback** badge); the wait before the GPU is tried again doubles with each failure in a row, up to 10 minutes, and "back on the GPU after N failed requests" says when it works again. Failures in a row log once | If it keeps failing, check the host's kernel log for GPU hangs (`dmesg`). When opening an issue, include the "Credit text details for a bug report" line that follows the warning |
| Log warning "Credits decoding on \<device\> doesn't match the reference decode: \<clip\> at \<size\>: \<reason\>. Credits detection keeps decoding on this GPU." | Once per start, in the background when the first Intro & Credits job that reads credits starts, each GPU decodes two small test clips and compares its frames with the CPU's. This one gave other frames, couldn't decode them, or took about a minute or more. Its credits are still read on the GPU: frames a few levels off the CPU's didn't change an answer where measured (some GPUs decode older MPEG-2 and MPEG-4 files that way every time) | Nothing to fix for the answers. For a decode error or a timeout, check the GPU is passed into the container the way previews use it; if the reason says frames differ, please open an issue with the line |
| Log line "season_audio had no answer for \<file\> this time: Not fingerprinting \<episode\>: N earlier fingerprint ffmpegs are still stuck reading their files" | Earlier fingerprint reads stalled on the media mount and can't be stopped until it answers; no more are started meanwhile, so episodes that still need fingerprinting get no season audio answer (nothing is held against the files) | Check the media mount (NFS/SMB) is responding. It clears on its own once the stuck reads finish; the next run matches the season |
| A file fails with "Couldn't read the file: Not reading \<path\>: N earlier ffprobes are still stuck reading their files", or a log line "season_audio (or credits_text) had no answer for \<file\> this time: … Not reading \<path\>: N earlier ffprobes are still stuck reading their files" | Earlier ffprobe reads stalled on the media mount; until they finish no new ffprobe is started, so new files can't be checked | Check the media mount is responding; it clears on its own once the stuck reads finish, and the files are tried again on the next run |
~~~~

## HDR & Dolby Vision (format table) (lines 1793-1794)

~~~~text
| Dolby Vision Profile 7/8 (with HDR10 fallback) | Tone-map the HDR10 fallback layer with hardware decode ([#178](https://github.com/stevezau/media_preview_generator/issues/178)) |
| Dolby Vision Profile 5 (no fallback layer) | Per-GPU specialist path (see below); software fallback uses libplacebo ([#172](https://github.com/stevezau/media_preview_generator/issues/172), [#178](https://github.com/stevezau/media_preview_generator/issues/178), [#212](https://github.com/stevezau/media_preview_generator/issues/212)) |
~~~~

## HDR & Dolby Vision > Dolby Vision Profile 5 (lines 1815-1817)

~~~~text
The image ships **jellyfin-ffmpeg 8.1.2** as its preferred FFmpeg because Jellyfin's fork carries a Dolby Vision tone-mapping patch that upstream FFmpeg lacks. Non-amd64 builds use the base image's FFmpeg 8.1.2.

Profile 7/8 (with HDR10 fallback) uses the standard tone-mapping chain and needs no Vulkan.
~~~~

## HDR & Dolby Vision > Container edge cases handled automatically (lines 1819-1824)

~~~~text
### Container edge cases handled automatically

The container handles these at startup. They're listed so you can read the logs when they mention DRI symlinks or Vulkan probe retries.

- **Intel GPU under `--runtime=nvidia`.** With both an Intel iGPU and an NVIDIA card under the NVIDIA container runtime, NVIDIA's tooling hides the Intel device from one OpenCL discovery path. The container re-adds the missing symlinks so the Intel iGPU stays usable for tone mapping.
- **NVIDIA Vulkan on dual-GPU hosts.** With both an Intel iGPU and an NVIDIA dGPU, Vulkan defaults to Intel, but Dolby Vision tone mapping is faster on the NVIDIA card. The container's Vulkan startup probe tries up to four configurations to force NVIDIA, so frames don't bounce between the two cards.
~~~~

## Rolling back to a previous version (WARNING block) (lines 1903-1923)

~~~~text
> **Rolling back from a version with Intro & Credits (settings schema v15 or newer).** The older binary doesn't know
> about the `intro_credits` job kind — it treats every job row it finds the same way, so a leftover Intro & Credits
> job comes back as a **full preview scan** of that job's libraries instead of quietly disappearing. Before you stop
> the container, **cancel any pending or running Intro & Credits jobs** from the Dashboard, or run this against your
> config volume's `jobs.db` (check `web/jobs.py`'s `jobs` table — columns `kind` and `status` — before running
> anything against a database you haven't looked at):
> ```bash
> sqlite3 /config/jobs.db "UPDATE jobs SET status='cancelled' WHERE kind='intro_credits' AND status IN ('pending','running')"
> ```
> This only stops the surprise scan; it doesn't restore markers already written to Plex or Jellyfin, and the older
> binary can't write or read them either way.
>
> **A `markers.db` at schema 3 is refused by older versions.** A version from before it logs "markers.db was created by a newer version" and its Intro & Credits can't open the database; your settings and previews are unaffected. Before migrating it, the app copies it once to `markers.db.pre-v3.bak` next to it (in `/config`). To roll back, stop the container and put that copy back as `markers.db`; what Intro & Credits stored since the migration is lost with it.
>
> **Intro & Credits schedules are worse: the older binary runs each one as a full preview scan on every tick.** While
> the new version is still running, open **Automation → Schedules** and **delete** (or **disable**) every schedule
> with the **Intro & Credits** badge. Both remove it from the scheduler's own database (`scheduler.db`) as well as
> from `schedules.json`. Editing `schedules.json` by hand isn't enough, because the older binary also starts the jobs
> already stored in `scheduler.db`, and there's no reliable command for those. Then keep the current
> `schedules.json`: in step 2, don't restore a `schedules.json` backup from before that change, or the schedules
> come back.
~~~~

## Rolling back to a previous version (lines 1927-1927)

~~~~text
> **Why it refuses to start.** An older binary would drop unknown fields on the next save, which once wiped a user's job history. Refusing to start is loud and recoverable; silent truncation is not.
~~~~
