---
title: Guides & Troubleshooting
heading: Guides & Troubleshooting
description: Use the Media Preview Generator web UI, trigger jobs from Sonarr, Radarr or Plex webhooks, handle HDR and Dolby
  Vision, and fix common problems.
render_with_liquid: false
---

> [Back to Docs](README.md)

Install and first-time setup are in [Getting started](getting-started.md). Exact setting values and API contracts are in the
[Configuration & API reference](reference.md).

## Contents

- [Web interface](#web-interface)
- [Setup Health checks](guides/previews-readiness.md)
- [Nodes](#remote-nodes)
- [Webhook integration](#webhook-integration)
- [Auto-trigger from Plex (no Sonarr/Radarr)](#auto-trigger-from-plex-no-sonarrradarr)
- [Intro & Credits](#intro--credits)
- [HDR & Dolby Vision](#hdr--dolby-vision)
- [Troubleshooting](#troubleshooting)
- [Back up and restore](#back-up-and-restore)
- [Rolling back to a previous version](#rolling-back-to-a-previous-version)
- [FAQ](faq.md)

---

## Web interface

### Setup wizard

The first time you open the web interface, the setup wizard connects a server and sets your access token.
[Getting started](getting-started.md#step-3-complete-the-setup-wizard) explains each step. Add more servers later from
the **Servers** page.

To test a path mapping, open the **Paths** step, paste a **File path on the server or webhook** under **Check a real
file** and choose **Check file**. It applies the mappings in the form and shows the container path and whether it is a
readable file, missing, a folder or unreadable. Check file starts no job and doesn't say which library owns the
file. Use **Setup Health** and a one-file job to verify the whole output path.

Reopening an unfinished setup resumes at the saved step and server. Saved path choices return. Unsaved field edits do not.

### Open the dashboard

1. Start the container.
2. Open `http://YOUR_SERVER_IP:8080`.
3. Sign in with your access token. See [Access token](getting-started.md#authentication-token) for where to find it.

The version you're running shows under the app's name in the top bar. A dot beside it means a newer version is out. Click
the version for the release notes.

The top bar has **Dashboard**, **Servers**, **Automation**, **Settings** and **Tools**. **Tools** opens the Inspector and
also holds **Library Health**, **Logs** and **Webhook activity**. On a phone, tap an entry in the
menu to list what's inside.

### Dashboard

- The **System** card shows each media server with its connection state, one line per worker group with its worker count,
  and the app version. With no server set up, a card links to the **Servers** page.
- **Quick actions** has **Start new job**, **Process a file or folder**, a button named after your next schedule that runs
  it at once (**Run Nightly previews now**, say), and links to the Inspector, Webhook activity and Logs.
- **Job statistics** shows Pending, Running, Completed, Failed, Cancelled and Total tiles, an outcome bar and the next
  schedule.
- The **Workers** panel has one card per worker group, with a row and **−** / **+** stepper for each device (including
  devices on [nodes](#remote-nodes)), and **Pause** / **Resume** and **Manage groups** in the header.
- **Jobs** is the job list, with status tabs, search, filters and per-job controls.

The Workers panel lists busy workers and workers with a problem (a CPU fallback, say) first. Idle workers fold into one
line ("N workers idle"). A device with more than 8 rows shows the first 8 plus a **Show N more** button. Rows with a problem
always stay visible.

Jobs have a priority: 1 is high, 2 normal, 3 low. A job's files run as soon as a worker that handles that job type is free.
Only job start-up (loading settings and listing the files) is limited, to 3 jobs at a time. A job waiting for a start-up
place shows **Waiting to start**. One whose files are listed but not yet picked up shows **Waiting for a free worker**.
Manual, webhook and scheduled jobs follow the same rules. Start-up order is priority, then creation time. Change a
waiting job's priority from the **Priority** menu in its row.

Priority also decides who gets the next free worker, file by file. A High job overtakes a running full scan without
cancelling or pausing it: the scan gets no new files until the High job is done. Jobs of the same priority take turns.

A job whose type has no open worker (every compatible worker group disabled or outside its hours) waits without taking a
start-up place, and other jobs can pass it. A schedule that comes due while its previous job is unfinished reuses that
job instead of starting another.

### Choosing media for a library scan

In **Start new job**, select your libraries and open **Filter media**:

- **Added to library** applies to all selected media: any time, the last X days, or a date range including both
  endpoints, in the app's timezone. It is the date your server added the item, not its release date or file modification
  time.
- **TV shows** keeps all seasons or the most recent X available seasons per show. The default count is 1 when you turn
  the limit on. Season numbers decide which are latest, and an ended show's final season still qualifies. Specials are
  excluded when limiting seasons.
- **Movies** keeps all release years or an inclusive year range. Leave either bound blank for an open-ended range, such as
  2020 onwards.

All applicable filters must match. If season 10 is the latest but season 9 was added yesterday, "latest 1 season" with
"last 7 days" does not select season 9. If the latest season already has previews, missing previews in older seasons
don't make those seasons eligible.

The summary shows active restrictions. **Clear** restores all selected media. Switching to movie-only or TV-only libraries
clears the other type's restrictions. **Missing only** is the default **Processing mode**.

**Processing order** sets the job order, separately from these filters. Newest and oldest use the library-added date and
apply within each library. Random mixes the selected files. Parallel workers can start or finish out of order. It applies
to Previews, Plex loudness and Plex voice activity. Intro & Credits always checks a season's episodes together.

The same filters work for Intro & Credits, Plex loudness and Plex voice activity jobs, and on scheduled **Whole library** jobs. A "last 30 days"
schedule moves its window forward on every job. A date range stays fixed. Webhooks, **Recently added** schedules and
**Process a file or folder** use their own selection rules.

### Letting new imports jump the queue

Open **Settings → Processing options → Job execution → Incoming job priority**. It sets the priority of jobs the app
creates when new media arrives: webhooks from Sonarr, Radarr, Plex, Emby and Jellyfin, and **Recently added** scans. The
default is **High**, so a freshly imported episode is processed within one file of arriving even while a full scan runs.
Set it to **Normal** for strict first-come, first-served order.

Manual jobs keep the priority you give them. A new **Previews** job starts at **Normal**. **Intro & Credits**,
**Plex loudness** and **Plex voice activity** jobs start at **Low**.

A schedule's **Priority** starts on **Default**. In a **Recently added** schedule, previews then use
**Incoming job priority**. In a **Whole library** schedule, previews run at **Normal**. In both, the other job types
run at **Low**. Pick **High**, **Normal** or **Low** to fix that schedule's priority.

### Process a file or folder

**Process a file or folder** runs **Previews**, **Intro & Credits**, **Plex loudness** or **Plex voice activity** for specific media. Tick one or more
job types, then pick at least one file or folder, in any mix of three ways:

- **Search.** Type a show, movie or episode name. The app searches your enabled servers and lists matches grouped by
  **Shows / Movies / Episodes**, each tagged with its server. Pick a show to process its episodes, or a movie or episode
  for just that file. The path comes from the server, so you don't need to know the in-container path.
- **Browse.** Open the folder picker and select a folder (every video inside) or one video file.
- **Paste paths.** The collapsible box takes one absolute container path per line.

Each pick becomes a removable chip. The start button processes the chips and any pasted paths. Per job type:

- Previews: **Publish to** limits both search and publishing. Regeneration applies to previews.
- Intro & Credits: **Search on** limits search results only. Processing uses the enabled servers that own the file. It can
  re-check completed work.
- Plex loudness and Plex voice activity: **Search on** limits search results only. Both need a Plex server and a CPU worker
  group, and have no force-regeneration option.

### The jobs list

**Jobs** opens on **Unfinished** work: pending and running jobs, including paused jobs and retries. The other tabs are
**Running**, **Pending**, **Completed**, **Failed**, **Cancelled**, **Chapter warnings** (only when a job has them) and
**All** (all jobs and history). Each shows a count where one applies. The search box finds jobs by title or ID, and
**Filters** adds server, library and job type. The trash menu clears finished jobs by status.

Row buttons:

- **View logs** opens the job's details.
- **Pause** / **Resume** holds or continues the job.
- **Retry now** skips a retry wait (see [Retries and attempts](#retries-and-attempts)).
- **Start now** skips a webhook batch's wait.
- **Cancel** stops the job.
- Finished jobs offer **View logs**, **Re-run** and **Delete**.

To act on many jobs, tick their checkboxes (or the header checkbox for every selectable job shown). The toolbar then shows
**Cancel (n)** for the ticked waiting and running jobs and **Delete finished (n)** for the ticked completed, failed and
cancelled jobs. A job waiting to retry is cancelled with its retries. Intro & Credits, loudness and voice activity jobs
started from the same request are indented beneath their originating job when both are on the current page.

**View logs** opens **Job details** with **Logs** and **Files** tabs. **Results by server** groups outcomes by server, with
file issues, detection sources and CPU fallback information when available. **Current activity** shows the current item
when the job provides it. The **Files** tab lists **Recorded outcomes** and **Requested paths** (the whole selection, with
search and pagination). A requested path may not be processed yet. An expanded row shows up to five requested paths, and
**View all** opens the Files tab.

### Pause and resume

| Control | What it does |
|---|---|
| **Pause** in the **Workers** header | Stops all processing. No new jobs start (manual, scheduled or webhook), and files already running stop where they are and carry on when you resume. It survives restarts. |
| **Resume** in the **Workers** header | Clears your manual pause. A [pause schedule](#pause-schedule) window can still hold processing until it ends. |
| **Pause** / **Resume** on a job row | Pauses that job only, whatever its type. Its running files finish and no new ones start. A schedule's stop time or **Pause** in the Workers header still stops running files where they are. |

Holds you set by hand and holds a schedule sets are independent. Resuming by hand can't clear a schedule stop, and a
schedule start can't clear a manual pause. **Resume** in the Workers header does not resume a job you paused on its own.

### Schedules

The Dashboard shows the next scheduled job in **Job statistics**, and **Quick actions** can run it now. Manage schedules on
the **Automation** page, under **Schedules**. **Add schedule** asks for:

- **Job type**: any of **Previews**, **Intro & Credits**, **Plex loudness** and **Plex voice activity**, as in **Start new job**. Each tick creates
  its own job.
- **Libraries**: all, or specific ones.
- **Files**: **Whole library**, or **Recently added** (see [Auto-trigger from Plex](#auto-trigger-from-plex-no-sonarrradarr)).
  Recently added makes previews only if Previews is ticked, then adds the other ticked job types for the files it finds.
- **When**: **Specific time**, **Interval** or **Cron expression**.
- **Stop time** (optional): pauses the schedule's running jobs at that time of day.
- **Priority** (see [Letting new imports jump the queue](#letting-new-imports-jump-the-queue)), and for a whole library
  **Processing order** (Previews, loudness and voice activity) and the same media filters as **Start new job**.

#### Built-in jobs

The app runs two daily jobs of its own. They have their own card below your schedules, with **Run now**, **Edit** and
**Disable**. You can change their time or switch them off, but not delete them.

- **Library Health check** counts what every library still needs, by default at 03:00. Afterwards it starts a
  low-priority catch-up job for each Plex library with 500 files or fewer still to do. The 500-file limit is fixed.
  Catch-up jobs show **Library Health** as their source in the jobs list. You can change its time, turn the
  daily check off, and turn the catch-up jobs off. **Check again** on the Library Health page works even when the daily
  check is off.
- **Check servers** puts back markers a server lost, by default at 04:30. It sits idle while Intro & Credits is off for
  every server, and waits while processing is paused. **Run now** works even when it is off. See
  [Check servers](#check-servers).

### Logs and webhook activity

Open **Tools → Logs** to follow application output. **View** switches between **Structured** rows and **Raw** text. The
**Source** filter narrows the loaded records, and **Wrap lines** controls long messages. **Group by source** keeps records
in time order within each source. **Copy** and **Download** keep the timestamp, level, module, function, line and message of
the visible records, and only those already loaded. The live status shows whether new entries are arriving and whether
the view follows them.

Open **Tools → Webhook activity** to see recent incoming deliveries. Filter by **Title or file**, **Source**, **Outcome** or
**Server**. The list keeps the 100 most recent deliveries, also after a restart. **Reset filters** restores the full list,
and **Refresh** fetches the current history. An empty list can mean the filters hid every delivery, or that the history failed to
load. Neither proves no webhook was sent.

### Settings

Open **Settings**. On a wide screen a side menu groups the sections. On a phone the same sections are in a picker at the
top. The sections are **Workers**, **Nodes**, **Pause schedule**, **Processing options**, **Intro & Credits**,
**Logging**, **Authentication**, **Backups** and **About**. A server's connection, libraries and path mappings are on the
**Servers** page.

To audit a server's settings (Plex FSEvent flags, Jellyfin trickplay flags, the Media Preview Bridge plugin, Plex config
folder writability, path mappings), open **Servers → Edit → Setup Health**. Every check is in the
[Setup Health guide](guides/previews-readiness.md).

Most Settings controls and the **Triggers** settings on the Automation page save as you edit. A status indicator in the page
header shows `Saving…` and then `Saved`. Toggles, sliders and dropdowns save immediately. Text fields save when you leave
them or about 1 second after you stop typing. Worker group edits use **Apply group changes**, and the pause schedule has
its own **Save**.

### Worker groups and availability

Open **Settings → Workers** (or **Manage groups** in the Dashboard's Workers header) to choose which jobs can use your
hardware. A group has:

- A **Name**.
- **Devices**: each the CPU or one detected GPU, once per group. Devices are listed under **This app** first,
  then under the name of each [node](#remote-nodes). Each device has its own **Workers** count (1 to 64) and the **Jobs** it
  may run: **Previews**, **Intro & Credits**, **Plex loudness** and **Plex voice activity**. A worker handles one file at a
  time.
- **Availability**: **Always available**, or **Weekly hours** with one or more time windows. It applies to every device
  in the group.

Add a device with **Add device**. Remove it to use zero workers on it. Start with one group and add more when devices
need different hours. **Add group**, **Add CPU group for loudness**, the enable switch, **Edit**, **Duplicate group** and
**Remove group** manage them. For a group with weekly hours, **This group's week** draws its active hours as a 7-day
graph, one lane per device. **Apply group changes** saves all edits at once and **Discard changes** drops them. If another
Settings session changed the groups first, applying shows a conflict instead of overwriting. Discard and reload before
editing again.

A CPU device can run every job type. A GPU device can run previews and Intro & Credits. Loudness and voice activity need CPU
workers, so with only GPU devices they wait until you add a CPU device. Chapter thumbnails stay part of Previews. A GPU
video job can still use CPU stages or CPU fallback. Set FFmpeg threads per GPU worker under **Processing options → GPU
device tuning**.

For example, an **Off-hours** group open daily 01:00 to 07:00 can hold 3 NVIDIA workers for previews and Intro & Credits
plus 10 CPU workers for loudness only. Outside those hours the group is idle. To keep loudness to one analysis at a time,
give a CPU device 1 worker and allow only loudness.

On the Dashboard, each device row in the **Workers** panel has a **−** / **+** stepper that changes its worker count and
saves at once. A decrease retires workers after their current files finish. An increase can restore workers that were
about to retire. The stepper never goes below 1. To use zero workers, remove the device in Settings or disable the group
(a disabled group shows **Enable** and keeps its counts).

A group's card says why it takes no new files: **Outside hours** (with its next opening), **Finishing current files**,
**Hardware unavailable**, **Node unavailable** or **Disabled**. While everything is paused, a line above the groups says
**Processing paused** and what paused it. No open workers means the job waits for capacity. Current files can still
finish. Counts from different open groups add, including groups that use the same device. Overlapping windows within one
group don't multiply its workers. The weekly peak is capped at 64 CPU and 64 GPU workers per machine (this app, and each
node on its own). The editor shows the current and peak totals.

Three controls decide when work runs:

| Control | Where | What it stops |
|---|---|---|
| Job schedule stop time | **Automation → Schedules** | Pauses that schedule's jobs and their active processing. It does not disable a worker group. |
| Worker availability | **Settings → Workers** | New file starts only. Closing a window lets current files finish. Days select when a window starts: Monday 23:00 to 07:00 runs Monday night through Tuesday morning, in the app's timezone. |
| Pause schedule | **Settings → Pause schedule** | All processing, including active files. |

A waiting job's row says why: no compatible workers, workers outside their hours, busy workers, or a full job limit. It
keeps its ID and unfinished files and continues when capacity returns.

### Routing rules

When you have both GPU and CPU workers making previews, routing rules send the files a CPU handles badly to a GPU worker.
Open **Settings → Processing options → Routing rules** to switch each rule on or off. With only GPU workers, or only CPU
workers, the rules change nothing.

| Rule | Starts | What happens to a matching file |
|---|---|---|
| **Dolby Vision Profile 5 needs a GPU** | On | It waits for a GPU worker, even a busy one. A CPU is much slower on these files and usually gets the colours wrong. |
| **HDR prefers a GPU** | Off | It waits for a GPU worker while your CPU workers have other files. A CPU worker with nothing else to do takes it, so no worker sits idle. |

A file goes to a CPU worker anyway when no GPU worker can take it: the GPU worker group is switched off or outside its
hours, or the only GPU worker is on a node that can't see the file. If a GPU can't decode the file, the
[GPU to CPU fallback](#automatic-gpu--cpu-fallback) still applies.

While files wait, the job card says so, for example `2 files waiting for a GPU (Dolby Vision Profile 5) · 120/340
completed`. The job log names each file when it starts waiting, and says when a CPU worker took one instead. Changes
apply to preview jobs started afterwards. Other job types don't use routing rules.

### Pause schedule

**Settings → Pause schedule** pauses all processing, including files already running, during weekly windows. Turn on
**Enable pause schedule**, then **Add window**. Each window has **Start days** (every day, weekdays, weekends or chosen days),
**Pause at** and **Resume at**, in the app's timezone. Days select when a window starts: Monday 23:00 to 07:00 ends Tuesday
morning. **Pause windows this week** draws them as a week graph. The section has its own **Save**. Windows are saved but not
applied while the toggle is off.

While a window is active, the Dashboard shows **Paused**. Scheduled jobs that come due are skipped and not caught up later.
Manual and webhook jobs can still be created. A manual **Pause** stays until you **Resume**, even after a window ends.

### Retries and attempts

**Settings → Processing options → Retry policy** has two controls:

- **Retry count**: 0 to 10, default 5. **0** turns retries off.
- **Initial retry delay**: 10 to 300 seconds, default 30. At 30 seconds the waits are 1 min, 2 min, 5 min, 15 min, then 1 h
  each. Other values scale those waits.

A file is retried when the media server hasn't indexed it yet or a per-file failure is recoverable. A job and its retries
stay one row in the list. While it retries, the row shows a **Retry N/M** chip and **Waiting to retry** with a countdown.
**Retry now** (on the row, or in **Job details**) skips the wait. In **Job details**, **Attempts** lists each attempt, such
as "1 original + 2 retries", so a retry count of 5 allows up to 6 attempts. Pick an attempt to read its log. **Files**
combines the results of all attempts. When the retries run out, the job reports the files that were still missing, and the
next scheduled scan picks them up. [Multi-server](multi-server.md#slow-backoff-retry-queue) has the full retry policy.

### Plex chapter thumbnails

Chapter thumbnails are optional images for the chapters Plex already knows about. They support Plex Media Server
**1.43.4 or newer**. The app never changes the video or Plex's chapter times.

1. Open **Servers → your Plex → Edit → Processing → Chapter thumbnails**, turn on **Generate chapter thumbnails**, and
   save. It is off by default. It lets this app write chapter images and update their references in Plex's database.
2. Open **Setup Health**. The app needs a Plex database it can identify on the same machine, or a compatible
   [Plex database node](#plex-on-another-machine-the-plex-database-node) beside Plex. For a node, pick it under **Edit →
   Connection → Plex database**. Intro & Credits can stay off.
3. In Plex's **Settings → Library → Generate chapter thumbnails**, select **Never**, so Plex doesn't repeat the work and
   replace these images. This Plex setting covers all its libraries. The app checks it but doesn't change it.
4. Run your usual **Previews** job. Existing schedules and webhooks include chapters while the toggle is on, and there is
   no separate chapter schedule. Extraction runs on the CPU within the existing worker and thread limits. A normal job
   keeps current previews and fills missing or stale chapter images. A title whose chapters all have images Plex made
   itself is left as it is. **Regenerate** rebuilds the enabled outputs, including those.

Extraction handles SDR, HDR10, HLG and Dolby Vision with a compatible HDR base layer, and tone-maps HDR chapter images to
SDR. Dolby Vision whose video declares an SDR curve (such as BT.709) and isn't Profile 5 is extracted as plain SDR.
Other Dolby Vision without that base layer, such as Profile 5, is skipped and the preview is kept. With several versions of
a title, the thumbnails come from one version, as in Plex. A version split into several files is skipped.

Worker cards show the chapter count and percentage as images are checked or attempted, followed by **Registering with
Plex**. Extraction runs on the CPU even on a GPU worker. The job's **Files** panel reports previews and chapters
separately:

| Result | Meaning |
|---|---|
| **Ready** | Chapter images are complete and registered with Plex. |
| **Waiting for Plex** | Plex has not indexed the file or analysed its chapters yet. The detail names what is missing. |
| **Failed** | Chapter extraction or registration failed. The detail gives the error, even when a retry is allowed. |
| **No chapters** | There are no chapter images to generate. |

Server summaries count previews and chapters separately, in files, not images. They name **Chapters updated**, **Chapters
already existed**, **Chapters waiting for Plex** and **Chapters failed**. Open **Files** for per-file details. A chapter
retry reuses completed output and doesn't regenerate a current preview. If seeking in the video stalls or the video's seek
index is damaged, the app tries to recover missing chapter images from its own previews, at lower resolution. A chapter
extraction stops after five minutes of active time. A file with no verified frame keeps a chapter failure. A chapter that
starts after the video ends is reported as past the end and gets no image.

Recovery uses the app's own previews only when they match the current file, so a preview file Plex made on its own isn't
used. The frame must fall within 5 seconds of the chapter start. A stall follows the retry policy. Proven file corruption
isn't retried. A partial chapter set is never registered with Plex, and the app never overwrites references another
publisher changed. **Ready** also needs Plex's API to show the expected image references.

The Dashboard reports how many past jobs ended with chapter issues. **Review chapter warnings** opens those saved results.
The count is of past jobs. A completed job with warnings can have working previews and incomplete chapters. Its details
offer **Re-run job**, which starts a new job with the original full selection and settings and keeps the old result.
**Retry now** applies only while a retry is pending.

Plex's normal file checks can rewrite chapter image references even when its own generation is set to **Never**. A later
Previews job restores those references without decoding images again. Plex can keep showing an older chapter image after
regeneration, even after reloading Plex Web. **Never** doesn't clear Plex's cached images. The first job after you turn
the toggle on rebuilds chapter images Plex made earlier, using Plex's existing chapter times. Plex's chapters and other
marker types are kept. Turning the toggle off keeps
the images already written. For connection and native-generation problems, see the
[chapter Setup Health checks](guides/previews-readiness.md#chapter-thumbnails).

### Automatic GPU to CPU fallback<a id="automatic-gpu--cpu-fallback"></a>

When FFmpeg fails on a GPU, the file tries your other GPUs first, then the CPU. That happens for:

- a codec the GPU's decoder doesn't support
- a hardware error (CUDA sync or transfer failure, VAAPI surface exhaustion, an OpenCL filter failing)
- FFmpeg stopped from outside (out of memory, a stalled or failing read)
- a crash before 95% of the thumbnails were written (past that, the thumbnails it wrote are published)

The file goes first to another GPU that has workers for that job type and hasn't tried it yet. This helps when your GPUs
decode different formats, such as an older NVIDIA card without HEVC next to an Intel iGPU with it. The file waits at the
front of the line for that GPU's next free worker while the job's other files keep going. The job shows **1 file waiting
for another GPU**, or **Waiting for another GPU** when nothing else in the job is left. A read or disk failure stays on its
worker.

When no other GPU is left, the worker holding the file retries it on the CPU. The job log records the reason ("Dolby Vision
Profile 5 rejected by Intel VAAPI", "signal kill (signal 11)"), and the worker card shows a yellow **CPU fallback** badge
with a toast. Intro & Credits work on a GPU worker shows the same badge whenever a step of it runs on the CPU instead.

When one GPU falls back on 5 files in a row, the bell shows **GPU keeps failing: files are running on the CPU** with the
last reason. It goes away once that GPU finishes a file on its own again. A finished job's summary says how many files ran on
the CPU because the GPU failed. The worker is busy on the CPU while the retry runs. If a lot of content never decodes on the
GPU, add a CPU worker group (**Settings → Workers**) so that content goes straight to CPU workers.

#### Slow scans on big libraries

A full scan first checks every file for an existing preview, then generates the missing ones. **Settings → Processing
options → Library scanning → Files checked at once** sets how many files the first step checks in parallel. Leave it on
**Auto** for most setups. Raise it if checking is slow on fast storage, or lower it if a single spinning disk thrashes. It
never starts more FFmpeg processes. Your worker counts govern those.

### Automation page

The **Automation** page has two tabs, switched from its side menu:

- **Triggers**: incoming webhooks from Radarr, Sonarr, Sportarr, Tdarr, FileFlows and custom scripts, and how to hook up
  Plex, Emby and Jellyfin. It has **Enable webhook processing**, **Delay before processing** and **Webhook secret**
  controls, a **Publish to which server?** menu that scopes the copy-ready webhook URLs to one server, and setup
  instructions for each source.
- **Schedules**: recurring job starts and optional stops (cron, interval or specific time). See [Schedules](#schedules).
  Worker hours live in Settings.

The Plex webhook and the Recently added scan are set up under **Servers → Edit → Webhook & Scanner**.

### Inspector

**Tools → Inspector** shows one film or episode on one page: its preview thumbnails, where its intro and credits are on each
server, the loudness measurements Plex reports for its audio tracks, and whether Plex has its voice activity.

- **Search.** Results appear as you type, from every server (or the one picked in the dropdown). A film several servers have
  is one row. Each row says whether the preview is ready (and how many thumbnails it has) and what Intro & Credits has for it:
  **Intro + credits**, **Intro only**, **Credits only**, **Credits set** (films), **Not checked yet** or **Nothing found**.
  A TV show opens in place: pick the season, then the episode, each with its own state. A path starting with `/` opens that
  file directly. Choosing a file folds the results away, and **Results for “…”** brings them back.
- Links. `/inspector?path=<file>` opens a file and can be bookmarked. The eye button on a job's file rows opens the
  Inspector on that file.
- The file. Four tiles show what your servers show, what the app found, the preview (how many thumbnails, how far apart,
  and where it stops if it is shorter than the video), and when Intro & Credits last checked it.
- **Timeline.** One strip of every preview thumbnail, each labelled with its time. Scroll it, drag it, use **‹ ›** to step ten
  thumbnails, or click the bar above it to jump. **Jump to** goes straight to the intro, the credits or a server's own markers.
  Under the strip, on the same scale, **Found by this app** shows the app's intro (blue) and credits (orange), then one row per server
  shows what that server gives viewers: this app's markers tinted, a server's own markers outlined in grey. Click a thumbnail to
  see it large. **←** / **→** step and **Esc** closes. Places the preview doesn't cover say **No preview**.
- **How it was decided** lists every source, what it found and whether it was used, agreed or was not used, with the reason.
  A file last checked by an earlier version shows the reason after its next Intro & Credits check. **On your servers** says, per server,
  what it shows, its Intro & Credits state and its preview. **File locations** opens to each preview's path (Plex's bundle
  BIF, Emby's BIF next to the video, Jellyfin's trickplay folder).
- **Loudness** shows each Plex audio track's integrated loudness, true peak, loudness range, threshold and gain offset, and
  whether Plex can normalize the track. These are Plex's own measurements, shown even when this app's loudness analysis is
  off. Missing or incomplete results are labelled. Opening the Inspector starts no analysis. Use **Start new job → Plex
  loudness** for that.
- **Voice activity** shows, per Plex server and file, whether Plex has voice activity for it. It reads and never
  starts a job. Use **Start new job → Plex voice activity** for that. See [Plex voice activity](plex-subtitle-auto-sync.md).
- A file not checked yet has the same page. The rows show what each server has today, and **Check Intro & Credits now**
  checks it.
- **Regenerate preview** rebuilds the preview for every server that has the file (a job on the Dashboard).
  **Re-detect Intro & Credits** asks every source again. While a job works on the file, a bar shows its progress, and the
  page reads the file again when the job ends.
- A path in no server's library says **Not in any library**. A file that has gone says **Gone from disk**. A server that
  can't be reached marks only its own row. An item with several files shows a switch between them.

**Reset** (next to **Adjust**) undoes what the Inspector or a server holds for the open file. Each entry asks first.

- **Use this app's markers for this file** sends this app's Intro & Credits markers to every server, replacing the ones a server
  detected itself even when it is set to keep its own. The file is read again as a job. The entry then reads **Keep the
  server's markers for this file**, which goes back to each server's setting. Neither switch removes markers this app
  already wrote: they stay until the server detects its own again, or a job replaces them.
- **Remove Plex's markers** (one entry per Plex server showing markers it made itself, named after the server)
  deletes those markers from Plex's database and reads the file again. Markers this app sent stay. It needs Plex database writes confirmed on **Servers** and
  a [Plex database node](remote-nodes.md) when Plex runs on another machine. Plex may detect its own again the next
  time it analyses the file.
- **Clear what this app found** forgets everything this app found for the file, locked and adjusted markers included, and reads
  it again as a job. Servers keep their current markers until that job finishes.
- **Delete preview** removes this app's preview from every server that has one. A preview a server made itself stays, and
  nothing is made again until the next job.

Preview thumbnails are 2 to 10 seconds apart, too coarse to place an edge, so **Adjust** reads frames one second apart straight
from the video. Only a file the app already knows is read. Frames are read on the CPU, and HDR10 and HLG frames are
tone-mapped like the previews. Dolby Vision Profile 5 frames aren't, so their colours look off. Nothing is written next to
your media.

### Library Health

**Tools → Library Health** shows, for every library on every server, how many files still need previews, chapter
thumbnails, loudness, voice activity or Intro & Credits. There is one card per server and one row per library, with the columns
**Previews**, **Chapters** (Plex with chapter thumbnails on), **Loudness**, **Voice**, **Intro** and **Credits**.

- The bold number is how many files still have work to do. For Intro and Credits, that means nobody has looked yet, and
  many shows have no intro. The striped part of the bar is files with nothing left to do. For Intro and Credits, the app
  looked and found none. For Chapters, it is files with no chapters in the video plus files that can't get thumbnails (a
  chapter that starts after the video ends, a version split across several files, a title Plex shows from another version,
  or a video no preview job could decode).
- A preview counts as there when its file is on disk (Jellyfin: when Jellyfin says it has one). On Emby and Jellyfin,
  Library Health doesn't check that it was made from the video that's there now. A preview job does, using the note
  this app saved beside its own preview. A preview with no note (made by the server or another tool) is kept as it is.
- A file a job found broken (a protected or unknown video codec, no frames, damaged audio, no readable length) counts as
  **can't be read** until the file changes. Loudness doesn't count files with no audio.
- A column that isn't counted says why. A feature turned off in Servers says so (**Loudness is off for this library**, for
  example) with a **Change in Servers** link. **Films don't get intro markers** is Intro on a movie library. **Plex only**
  is Loudness or Voice on Emby or Jellyfin. **Movies and TV only** is Chapters, Intro, Credits, Loudness or Voice on a
  Plex Photo library.
- Click a number to list those files. From the list you can open a file in the Inspector, or start the matching job
  (previews, loudness, voice activity or Intro & Credits) for exactly those files. Past 1,000 files, the job covers the whole library.
  Chapters starts preview jobs for exactly those files, and existing previews are skipped.

Checking only reads. It never changes your servers or files. **Check again** runs it, and it runs every night at 03:00. After
the nightly check, a Plex library with up to 500 files still missing previews or chapter thumbnails gets one low-priority
job for exactly those files (for example, chapter thumbnails Plex dropped when it re-read an upgraded file). A library with
more is left to your own scan or schedule.

Plex with access to its database, directly or through a
[Plex database node](#plex-on-another-machine-the-plex-database-node), takes seconds, even for 100,000+ files. Without that
(for example, Plex's folder on a network share such as Docker Desktop's mount of a Windows folder), only previews are
counted. Jellyfin Intro and Credits and Emby previews take longer, because they need one request or folder read per file.
Until a check finishes, they show the last check's numbers.

Two notices can appear here and in the bell at the top of every page:

- **"N previews are made but Plex isn't showing them."** The preview file exists, but Plex hasn't re-read the video since.
  **Review & fix** asks Plex to re-read those videos one at a time, in the background. Plex can take a few seconds each, so
  thousands take hours. No previews are made again. A re-read clears chapter thumbnails, so if those are on, a preview job
  adds them back afterwards. Dismiss the bell notice if a few never clear. A failed check shows in the bell too.
- **"New previews only show in Plex after its maintenance window (…)"** (the hours are Plex's own, under Plex Settings →
  Scheduled Tasks). No action needed. To see
  new previews within a minute, set the Plex jobs listed there to "As a scheduled task and when media is added". Setup
  Health offers the change. A server this app makes chapter thumbnails for is asked straight away, because those need Plex
  to re-read the file first.
  Jobs this app does itself for the server, such as voice activity detection when voice activity is on, are recommended
  as **Never**.

### Reverse proxy

To expose the web UI outside your local network, for example with HTTPS or a custom domain, put it behind a reverse proxy
such as Nginx, Apache or Traefik. The app listens on port `8080` (HTTP) and the proxy forwards requests to it. The web UI
uses WebSocket (Socket.IO) for live updates, so the proxy must forward WebSocket upgrade requests. The events are in
[WebSocket events](reference.md#websocket-events). A proxy that has its own sign-in can sign users in here too. See
[Reverse proxy sign-in](reference.md#reverse-proxy-sign-in-auth_methodproxy).

#### Nginx

```nginx
location / {
    proxy_pass http://localhost:8080;
    proxy_http_version 1.1;
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection "upgrade";
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
}
```

#### Apache

Enable the required modules first:

```bash
sudo a2enmod proxy proxy_http proxy_wstunnel rewrite headers
sudo systemctl restart apache2
```

Example HTTPS virtual host:

```apache
<VirtualHost *:443>
    ServerName previews.example.com

    SSLEngine On
    SSLCertificateFile    /etc/letsencrypt/live/example.com/fullchain.pem
    SSLCertificateKeyFile /etc/letsencrypt/live/example.com/privkey.pem
    SSLProtocol +TLSv1.2

    RequestHeader set X-Forwarded-Proto https
    RequestHeader set X-Forwarded-Ssl on

    RewriteEngine On
    RewriteCond %{HTTP:Upgrade} =websocket [NC]
    RewriteRule /(.*) ws://127.0.0.1:8080/$1 [P,L]

    ProxyPass / http://127.0.0.1:8080/
    ProxyPassReverse / http://127.0.0.1:8080/

    ProxyRequests Off
    ProxyPreserveHost On

    Header edit Location ^http://(.*)$ https://$1
</VirtualHost>
```

#### Traefik

Traefik v2 and later forwards WebSocket upgrade headers automatically. A standard HTTP router and service is enough.

### Authentication

The web interface signs in with an access token. It comes from one of three places:

1. Generated: created on first run and saved to `/config/auth.json`.
2. Custom: set your own in the setup wizard (the **Security** step).
3. Fixed: set the `WEB_AUTH_TOKEN` environment variable. It overrides the wizard setting.

A media server token, API key or password inside an error shows as `****` in the app log (tracebacks included), in a job's
error and log, and in the Files panel.

If a button says the page's security token is out of date, reload the page. **Sign out** signs out this browser only.
Changing the access token signs out every browser. The browser that sets the token in the setup wizard, or restores a
full backup, stays signed in.

Scripts send the token in a header on every request. Signing in once with `POST /api/auth/login` and reusing the cookie
doesn't work for changes:

```bash
# Bearer token
curl -H "Authorization: Bearer YOUR_TOKEN" http://localhost:8080/api/jobs

# X-Auth-Token header
curl -H "X-Auth-Token: YOUR_TOKEN" http://localhost:8080/api/jobs
```

With a proxy that has its own sign-in, set `AUTH_METHOD=proxy` so people who come through the proxy skip the token page. See
[Reverse proxy sign-in](reference.md#reverse-proxy-sign-in-auth_methodproxy). Wrong access tokens and webhook secrets are rate limited, and so are some API calls.
[Authentication](reference.md#authentication) and [Rate limiting](reference.md#rate-limiting) in the reference have the
details.

---
## Nodes<a id="remote-nodes"></a>

[Use another machine's GPU](remote-nodes.md) explains what nodes are for and has a quick setup. This section has the
details.

A **node** is another machine that helps this app. The app keeps the queue, the schedules, your server tokens and every
write to your servers. A node runs the heavy step it is handed and sends the result back. A node has one or both roles:

- A **worker node** lends its GPU or CPU for every job type. It must be able to read your media. It never gets a server
  token and writes nothing outside its own temp folder.
- A **Plex database node** runs where Plex runs (Linux, Windows or macOS) and opens Plex's database for Intro & Credits,
  chapter thumbnails, loudness, voice activity and Library Health counts.

### Running a worker node

On a Mac with Apple silicon, install the [macOS worker node](https://github.com/stevezau/media_preview_generator/blob/dev/nodes/macos/README-worker.md)
natively to use its GPU. On other machines, use the app's own image, the same tag as the app, started with `MODE=node`:

```bash
docker run -d --name media-preview-node -p 9494:9494 \
  -e MODE=node -e NODE_NAME=gpu-box -e PUID=1000 -e PGID=1000 \
  --device /dev/dri:/dev/dri \
  -v /path/to/media:/media:ro -v /path/to/node/config:/config \
  stevezzau/media_preview_generator:latest
```

- `NODE_NAME` is the name the app shows for it.
- Mount your media read-only. If you mount it at the same path as in the app's container, the mappings **Add node** fills
  in work unchanged.
- Pass the GPU the same way you pass it to the app. For NVIDIA, use `--gpus all -e NVIDIA_DRIVER_CAPABILITIES=all` (Dolby
  Vision tone mapping needs the second). Keep `--device /dev/dri:/dev/dri` only for an Intel or AMD GPU. Without
  `/dev/dri` the container doesn't start ("error gathering device information").
- The node makes its own key and prints it once in `docker logs`. To pick your own, add `-e NODE_KEY=...` with a key from
  `openssl rand -hex 24`, or put it in a file and set `FILE__NODE_KEY` to the file's path.
- A compose file is in [`nodes/worker/`](https://github.com/stevezau/media_preview_generator/blob/dev/nodes/worker/docker-compose.yml).

### Adding a node

1. Open **Settings → Nodes → Add node**, enter a name, the node's address (`http://machine:9494`) and its key, then click
   **Connect**.
2. Click **Next: where it sees your media**. For each library, enter the folder this app uses and the folder the node sees
   the same files at, then click **Test access** and **Save**. You can change the mappings later on the node's **Media**
   tab.
   - **Test access** takes 3 real files per library and checks that the node sees each one with the same size and modified
     time (within 2 seconds, for shares that store coarser times). A wrong mapping shows the exact path tried.
   - A library with no mapping row is skipped: the node never takes its files, so other workers do. To keep one library
     off the node, give every other library its own row and leave that one out.
   - If a library's files are links into another folder, the node follows a link only into a folder it has a row for, so
     add a row for the folder the links point into.
3. Open **Settings → Workers** and add the node's GPU or CPU to a worker group. Its devices are listed under the node's
   name, after **This app**'s own. Hours, job types and worker counts work as for this app's devices.

The node card shows its state: **Ready**, **Connecting…** (not checked yet), **Offline**, **Key refused**, **Update needed**,
**FFmpeg missing**, **Temp folder problem**, **Access problem**, **GPU lost**, **Added twice** (the same machine at two
addresses) or **Turned off**. Only a ready node gets work. A node that lost a GPU pauses only that GPU's workers:
its other GPUs and its CPU workers keep running. Each node also
has its own **Setup Health** and **Log** tabs.

If a node goes away mid-file, the file goes back to the line and runs on another worker. A file the node can't see at its
mapped path also goes to another worker, and fails only when no other worker can run it. Three different files it can't see
within 10 minutes pause it with **Access problem** until **Test access** passes, or until the check it runs every 5
minutes does. A file that changed since this app last looked at it doesn't count.

### Updating a node

When you update this app, update every worker node to the same image tag. Until then its card says **Update needed** and it
gets no work. Pull the new image and recreate the container with the same settings, keeping its `/config`:
`docker compose pull && docker compose up -d`, or `docker pull`, then
`docker stop media-preview-node && docker rm media-preview-node` and the same `docker run` again. Watchtower can update nodes
too.

A Plex database node only has to be new enough, and its Setup Health says when it isn't. On Linux, set its image tag to the
one in [`nodes/plex-db/docker-compose.yml`](https://github.com/stevezau/media_preview_generator/blob/dev/nodes/plex-db/docker-compose.yml)
and run `docker compose pull && docker compose up -d`. Keep its `/config` volume, which holds the loudness undo record. If
your container has no `/config` volume, add `-v plex-db-node-config:/config` (or the compose file's `volumes:` line), or it
writes no loudness. On Windows, download `PlexDbNode-windows.zip` from the newest
[Plex database node release](https://github.com/stevezau/media_preview_generator/releases) and run its `install.ps1` again
with the options you installed with (`-Port`, `-PlexConfigDir`). On macOS, download `PlexDbNode-macos.tar.gz` from the
same release and run its `install.sh` again with your options. The key stays.

### Removing a node

Open the node and click **Remove** on its **Settings** tab. A node that a worker group or a Plex server still uses can't be
removed until you take it out of them. The node keeps running after that. Stop and delete its container (`docker compose
down` in its folder, or `docker rm -f media-preview-node`) and, if you won't add it again, its `/config` folder.

A Plex database node keeps the undo record of its loudness writes in `/config` (`loudness-writes.jsonl`; on Windows, in
`%LOCALAPPDATA%\MediaPreviewGenerator\node`; on macOS, in `~/Library/Application Support/MediaPreviewGenerator/node`).
Keep it, or [undo](plex-loudness-normalization.md#undoing-it) those writes first. On Windows, remove the node with its
`uninstall.ps1`, and on macOS with its `uninstall.sh`. Both keep the record.

### Plex on another machine

Run a Plex database node beside Plex: the
[Linux image](https://github.com/stevezau/media_preview_generator/blob/dev/nodes/plex-db/README.md) or the
[Windows build](https://github.com/stevezau/media_preview_generator/blob/dev/nodes/windows/README.md) or the
[macOS build](https://github.com/stevezau/media_preview_generator/blob/dev/nodes/macos/README.md). Add it under
**Settings → Nodes**, then pick it in **Servers → your Plex → Edit → Connection → Plex database**. An existing Plex database node that
uses `AGENT_TOKEN` keeps working and shows on the Nodes page.

Plex on Windows with this app in Docker Desktop on the same PC needs the Windows node too. Its address is
`http://host.docker.internal:9494`. If Plex runs as a service or starts before anyone signs in, install the Windows node
with `-AtStartup` so it starts at boot too. Plex's Windows user must be an administrator.

Plex on a Mac with this app in Docker Desktop on the same Mac needs the macOS node too, at the same address. It starts
when Plex's user signs in, as Plex for macOS does.

### One node with both roles

On the machine that runs Plex, one container can be both the worker node and the Plex database node. Start the app's image
as a worker node (above), then add `-e NODE_ROLES=worker,plex_db`, Plex's config folder and where it is inside the
container:

```bash
docker run -d --name media-preview-node -p 9494:9494 \
  -e MODE=node -e NODE_NAME=plex-box -e NODE_ROLES=worker,plex_db -e PUID=1000 -e PGID=1000 \
  -e PLEX_CONFIG_DIR="/plex/Library/Application Support/Plex Media Server" \
  --device /dev/dri:/dev/dri \
  -v /path/to/media:/media:ro -v /path/to/plex/config:/plex -v /path/to/node/config:/config \
  stevezzau/media_preview_generator:latest
```

- Keep `--device /dev/dri:/dev/dri` only for an Intel or AMD GPU.
- Set `PUID` and `PGID` to the user Plex runs as. The node writes Plex's database as that user.
- Don't mount Plex's config folder read-only.
- Add it once under **Settings → Nodes**, then use it in a worker group and as your Plex's **Plex database**.

### A node behind a reverse proxy

Send only this app's traffic to the node through the proxy, and give anything else that reaches it the right key. The node
sees every request through a proxy as coming from the proxy's address, and its limits are per address. After too many wrong
keys it holds back everyone behind that proxy for a while, and one address can hold only so many connections open.

If the node's https certificate is your own (self-signed, or from your own certificate authority), the app has to trust it.
Put a file in the app's container that holds the usual public authorities plus yours (for example your host's
`/etc/ssl/certs/ca-certificates.crt` with your certificate added at the end) and set `REQUESTS_CA_BUNDLE` to its path. It
replaces the app's built-in list for every https connection, Plex, Emby and Jellyfin included, so keep the public
authorities in it.

---

## Webhook integration

Create previews when Radarr or Sonarr imports new media, or when a tool such as Tdarr or a script changes a file. A webhook
processes only the imported files, after a delay that gives your media server time to index them.

### Prerequisites

- Media Preview Generator running with the web UI accessible.
- Radarr, Sonarr or another tool that can send a webhook.
- At least one media server on the **Servers** page (Plex, Emby or Jellyfin, in any combination). Work from Sonarr,
  Radarr or a script is published to every server that owns the file. A media server's own webhook covers only that
  server ([exception for Plex](multi-server.md#webhook-configuration-per-vendor)).

### Webhook secret

Webhooks authenticate with your access token by default. You can set a separate **webhook secret** instead:

1. On **Automation → Triggers**, click **Generate** next to **Webhook secret**, which saves it. To choose your own, type
   it and click **Save secret**. When a secret is already set, the app asks before replacing it. It can't be the same as
   your access token.
2. Use the secret wherever these steps say token.

In Radarr and Sonarr, leave **Username** empty and put the token or webhook secret in **Password**, which works in all
versions. If your webhook form has a Headers section, you can add a header instead: **Key** `X-Auth-Token`, **Value** the
token or webhook secret. The `Authorization: Bearer` header works too.

### Configure Radarr

1. Open **Automation → Triggers** and copy the **Radarr Webhook URL**.
2. In Radarr, go to **Settings → Connect → + → Webhook**.
3. Set **Name** to `Media Preview Generator` and **URL** to the Radarr Webhook URL.
4. Under **Events**, turn on **On Import** and **On Upgrade**.
5. Authenticate as described in [Webhook secret](#webhook-secret).
6. Click **Test**, then **Save**.

### Configure Sonarr

1. Copy the **Sonarr Webhook URL** from **Automation → Triggers**.
2. In Sonarr, go to **Settings → Connect → + → Webhook**.
3. Set **Name** to `Media Preview Generator` and **URL** to the Sonarr Webhook URL.
4. Under **Events**, turn on **On File Import** and **On File Upgrade**. **On Import Complete** can stay on. Files it lists
   that a per-file event already sent are skipped. A file only it lists is still processed.
5. Authenticate as described in [Webhook secret](#webhook-secret).
6. Click **Test**, then **Save**.

### Set a delay per webhook URL

Append `?delay=<seconds>` to the copied webhook URL to override **Delay before processing** for that request. Use a whole
number from 1 to 3600 (up to one hour). For example, give movie imports 30 seconds and allow five minutes for an episode
batch:

```text
http://your-server:8080/api/webhooks/radarr?delay=30
http://your-server:8080/api/webhooks/sonarr?delay=300
```

If the URL already contains a query parameter such as `server_id` or `token`, append `&delay=30` instead:

```text
http://your-server:8080/api/webhooks/radarr?server_id=plex-main&delay=30
```

Without `delay`, every webhook URL uses the global setting. `delay` sets the initial wait only. Automatic retries keep their
own backoff, and a manual **Reprocess** skips the initial wait.

For Plex, Emby or Jellyfin, use `/api/webhooks/incoming?token=YOUR_TOKEN&delay=30`.

Keep the delay the same on every URL of one source: when requests in a batch use different delays, the latest sets the
timer. Duplicate notifications don't reset it. Pending webhook jobs keep their deadline across a restart when automatic job
recovery is on. Media-server scan requests still happen when each import arrives.

### Custom webhook (Tdarr, scripts, etc.)

The custom webhook starts preview generation when a tool POSTs a file path. Use it when a tool such as Tdarr changes a file
after Sonarr or Radarr imported it. Sonarr and Radarr send no new webhook then, because no import happened.

Send `POST /api/webhooks/custom` with one file or several:

```json
{
  "file_path": "/media/movies/Movie (2024)/Movie.mkv"
}
```

```json
{
  "file_paths": [
    "/media/tv/Show/Season 01/S01E01.mkv",
    "/media/tv/Show/Season 01/S01E02.mkv"
  ],
  "title": "Optional display label"
}
```

`title` is a label shown in the jobs list (default: the first file's name). `{"eventType": "Test"}` checks the connection
without processing anything. Authenticate as described in [Webhook secret](#webhook-secret). The
[reference](reference.md#post-apiwebhookscustom) has every field.

#### Configure Tdarr

Tdarr has no built-in webhooks. Use the **Send Web Request** Flow plugin to POST to the custom endpoint after each transcode.

1. In the web UI, open **Automation → Triggers** and copy the **Custom Webhook URL**.
2. In Tdarr, open the **Flow** you want to trigger previews from.
3. Add a **Send Web Request** plugin after your transcode step.
4. Configure the plugin:
   - **Method**: `POST`
   - **Request URL**: the Custom Webhook URL (for example `http://your-server:8080/api/webhooks/custom`)
   - **Request Headers**: `{"Content-Type": "application/json", "X-Auth-Token": "YOUR_TOKEN"}`
   - **Request Body**: `{"file_path": "{{{args.inputFileObj._id}}}"}`
5. Save the Flow.

Tdarr replaces `{{{args.inputFileObj._id}}}` with the full path of the transcoded file.

> [!TIP]
> If the webhook request fails (for example the server is briefly down), add a **Reset Flow Error** plugin after the Send
> Web Request step so Tdarr doesn't mark the whole transcode as failed.

#### Configure FileFlows

FileFlows needs two nodes at the end of your flow: **Set Variable** to build the final output path, then **Web Request** to
POST it to the custom endpoint.

1. In FileFlows, install the **Web** plugin (Plugins page, search "Web") so the **Web Request** node becomes available.
2. Open the **Flow** you want to trigger previews from.
3. Add a **Set Variable** node just before the Web Request. FileFlows has no "final output path" variable, so build it from
   the folder, final filename and extension:
   - **Variable**: `output_file`
   - **Value**: `{folder.Orig.FullName}/{file.NameNoExtension}{ext}`
4. Add a **Web Request** node after the Set Variable node:
   - **Method**: `POST`
   - **URL**: the Custom Webhook URL (for example `http://your-server:8080/api/webhooks/custom`)
   - **Content Type**: `JSON`
   - **Headers**: key `X-Auth-Token`, value `YOUR_TOKEN`
   - **Body**: `{"file_path": "{output_file}"}`
5. Save the flow.

FileFlows replaces `{output_file}` with the absolute path of the file as it exists at the end of the flow, after any rename or
re-extension steps.

#### curl example

```bash
curl -X POST "http://your-server:8080/api/webhooks/custom" \
  -H "Content-Type: application/json" \
  -H "X-Auth-Token: YOUR_TOKEN" \
  -d '{"file_path": "/media/movies/Movie (2024)/Movie.mkv"}'
```

### Webhook settings

These settings are on **Automation → Triggers**. They save as you edit.

| Setting | Default | Description |
|---------|---------|-------------|
| **Enable webhook processing** | On | Master toggle |
| **Delay before processing** | 60 s | Initial wait for every webhook URL (slider: 10 to 300 s). Override per request with `delay`. |
| **Webhook secret** | empty | A separate token for webhooks. See [Webhook secret](#webhook-secret). |

Webhook processing uses each server's library selection (**Servers → Edit → Libraries**). If a webhook path belongs to a
library that isn't selected, it is skipped.

### Batching and the delay

The delay gives your media server time to add a new file to its library. Plex and Emby previews are written from the
file itself. Work that needs the server to list the file first is retried with a backoff (see [Retries and
attempts](#retries-and-attempts)). Once the retries run out, the job says how many files still need attention, and the next
scheduled scan picks them up.

On the Radarr, Sonarr, Sportarr, custom and `/api/webhooks/plex` URLs, files imported in quick succession (a season pack,
say) are batched per source and server selection. Each accepted new file resets the timer to that request's delay. A batch is ready when the
timer expires or it reaches its maximum age: 10 minutes, or the longest delay accepted into the batch if that is longer,
measured from its first file. Files arriving after that start the next batch. Radarr and Sonarr have separate batches, so a
new episode doesn't extend a movie's wait. The `/incoming` and `/server/<server_id>` URLs keep a separate job for each file
version (a whole show or season added in Plex is one job), each with its own deadline. [Register with Plex](#plex-webhook) uses the `/server/<server_id>` URL.

For example, Sonarr imports 10 episodes over 30 seconds with a 60 s delay. The timer resets as each episode arrives. One job
runs 60 seconds after the last episode and processes all 10 files.

In the **Jobs** list, a webhook job shows a label like "Sonarr: 3 files", and **Show files** expands the list.
**Tools → Webhook activity** lists each delivery and its outcome. When the job runs, the app finds the configured servers
that own each path (only the sender for a media server's own webhook), processes the file once, and publishes to each
server in its own format. Files that already have a fresh
preview are skipped.

A file already replaced by a newer one when its job runs isn't retried. This happens when Sonarr or Radarr imports the same
episode or movie again under a new name. The Files panel shows **Gone from disk**, and the newer file is processed on its
own. Any other missing file is retried as usual.

---

## Auto-trigger from Plex (no Sonarr/Radarr)

For media you add to Plex by hand (copying files into a watched folder, importing through Plex, or any tool other than
Sonarr, Radarr or Tdarr), two built-in options start preview generation. Both are under **Servers → your Plex → Edit →
Webhook & Scanner** and feed the same job pipeline as the other webhooks.

> [!IMPORTANT]
> Both options trigger only on new library items. When Sonarr or Radarr upgrades a file in place, Plex keeps the same
> library item, so neither option sees it. Use the Sonarr and Radarr webhooks (On Upgrade) for that.

### Plex webhook

The app registers its own `/api/webhooks/server/<server_id>` address through Plex's account API, so you don't have to paste
anything into Plex Web → Settings → Webhooks (you can if you prefer).

It needs:

- An active Plex Pass subscription on the server-owner account.
- Mobile push notifications turned on in your Plex server (Plex Web → Settings → General, **Enable mobile push
  notifications**). Plex drops library events when push is off. You don't have to use mobile push.

To set it up:

1. Open **Servers → your Plex → Edit → Webhook & Scanner**.
2. The URL field is pre-filled with the address you're using to reach the app, which is usually right when Plex and the app
   share a host. If Plex is on another host or behind a different network or proxy, replace it with a URL Plex can reach.
3. Click **Register with Plex**. If your account has no Plex Pass, the page says so.
4. To confirm, check Plex Web → Settings → Webhooks for your URL. **Remove from Plex** unregisters it.

Plex sends an event whenever a new item is added, and the app creates a job for that Plex server only. For your other
servers, set up their own webhooks.
**Register with Plex** adds your webhook secret to the stored URL as `?token=…`, and makes a secret first if you have
none. The URL never holds your access token. Saving a new webhook secret updates the registered URL by itself, and so does
the next start for a webhook registered with another token. At start-up the app updates only webhooks at the address
saved on the server, and changes their token, not their address. Click **Re-register with Plex** if the log says that
failed.

### Recently added scan<a id="option-b--recently-added-scanner-universal"></a>

A scheduled check for items Plex added within a look-back window. It needs no Plex Pass and no push notifications, but new
items wait up to one polling interval.

A scanner is a schedule. You create, edit, turn on, turn off and delete it on the **Schedules** tab, and you can have
several scanners with different libraries, intervals or look-back windows. For example, scan Movies every 15 minutes with a
1-hour look back, and your 4K library every 6 hours with a 24-hour look back.

1. Open **Automation → Schedules** and click **Add schedule** (or **Edit** on an existing scanner). The **Recently added scan**
   card under **Servers → Edit → Webhook & Scanner** has **Edit schedules** and **Scan all now**.
2. Under **Files**, choose **Recently added**. Under **When**, pick how often it runs (an interval suits a scanner).
3. Choose a **Look back** window: 15 minutes, 30 minutes, 1 hour (default), 2 hours, 6 hours, 24 hours, 3 days or 7 days.
4. Pick a server and libraries (or leave all) and save.

Items that already have previews are skipped, so a larger window is cheap. Pick a window a few times your scan interval so a
short outage doesn't cause missed items. The default 1 hour is 4 times a 15-minute interval. The Library column of the
Schedules table shows a scanner as **Recently added** with its look-back window.

### Which option to pick

| | Plex webhook | Recently added scan |
|---|---|---|
| Latency | Instant | Up to your scan interval |
| Plex Pass required | Yes | No |
| Other Plex requirements | Mobile push notifications on | None |
| Detects new items | Yes | Yes |
| Detects in-place file upgrades | No | No |
| Network requirement | Plex must be able to reach this app | This app must be able to reach Plex |

You can turn on both. The scanner then catches any new-item event Plex drops.

---
## Intro & Credits

Intro & Credits creates Skip Intro and Skip Credits markers for Plex, Jellyfin and Emby. Each file is checked once, using its
chapters, online databases, the theme tune matched across a season, and the on-screen credit roll. The markers are then
published to every server that has the file. A marker is published only when the evidence agrees. Otherwise nothing is
written for that marker type. [Skip intro and credits](skip-intro-credits.md) explains the feature, and the
[reference](reference.md#intro--credits) has every setting.

### Turning it on

Detection settings are shared by every server and live in **Settings → Intro & Credits**. What each server receives is set
per server, in **Servers → (server) → Edit → Processing → Intro & Credits → Send Intro & Credits markers to this server**. A
server is off by default, even after you set up the shared settings.

Once the switch is on, that server's **Libraries** tab gets an **Intro & Credits** column beside **Previews**. Switch on the
libraries that get markers. The two columns are independent: a library can get markers without previews, or previews without
markers. Sports libraries start off, and you can switch one on by hand. Plex Photo libraries aren't supported.

Turning the per-server switch off, or revoking the Plex database-write confirmation, takes effect immediately, including for a
job that's already running: its next per-file write to that server is skipped.

### Sources and the publish rule

In **Settings → Intro & Credits**, **Where to check** lists every source in the order it's checked. Drag to reorder. Each
source's ⓘ says what it is and when it's used.

| Source | Notes |
|---|---|
| Chapters inside the file | Free, and exact when present. On a TV episode (a file whose name has a season and an episode number) a chapter named `Ending` counts as credits. On a movie it doesn't, because it is usually the last scene. `End` alone never counts. An intro chapter counts as much longer than the rest of the season's when it is more than twice their median and more than 30 seconds longer than it, and at least 2 other episodes have one. It doesn't decide alone: another source that isn't a server's own marker has to agree. When none does, the other sources decide without the chapter where they can. |
| TheIntroDB | Optional **API key** (masked once saved). Works without a key. Your own free key raises the daily limit. Off by default. See below. |
| IntroDB.app | No key needed. TV only. |
| SkipDB | Free. Counts only an answer matched to your file's own length, and only once another source agrees with it. |
| Matching audio across a season | TV intros. Finds the theme tune a season's episodes share and publishes an intro by itself when nothing else answers, so a show no online database has still gets intros. Needs an ffmpeg with chromaprint, which the amd64 Docker image has. Elsewhere Settings shows **Not available** and why. It uses the CPU on the worker that runs the file. |
| On-screen credit text | Finds where the credit roll starts from text on screen near the end of the file ([where it looks](#where-to-look-for-credits)). It publishes credits on its own, and stops the skip at the last credit when a scene follows the roll. When an episode shows names while its last scene is still playing, the skip starts after that scene ([details](#credits-over-an-episodes-last-scene)). A GPU worker uses its GPU when a quick self-test shows it finds the same text as the CPU. A CPU worker uses the CPU. On TV recordings with a channel logo or other on-screen graphics it is about as accurate as Plex's own credits detection. It gives no answer for a file with text on screen through most of its ending (a burnt-in timecode). On TV recordings with channel graphics it can skip into the story, and it can put credits on sports broadcasts, which have none. A file that stops before the length it says it has (a download cut short) has no ending to read: the job log says so, and the file isn't read again until it changes. A file that times out is left alone for a day unless it changes or you **Re-detect** it. |
| Markers already on your servers | A second opinion only. See below. |

How a file is decided:

- Each marker type is decided on its own, so one can be sent when the other isn't found.
- Two answers agree when their intro ends are within 5 seconds, or their credits starts within 10 seconds. When sources
  agree, the one higher in your order supplies an intro's end or a credits start. Season audio's intro end is used over
  IntroDB's or TheIntroDB's, and credit text can set where credits start.
- Chapters decide on their own, unless two other independent sources agree on something different.
- An online database's answer is published once an independent source agrees with it: credit text, season audio, another
  database, or a server's own marker. IntroDB and TheIntroDB count as one source.
- When season audio and an online database both have the titles but don't agree on where they end, the intro is the part
  both cover. That part has to be at least 20 seconds long, or 10 when the show's name is on screen in season audio's
  intro. With the name on screen and a season audio intro under 10 seconds, the listing has to cover all of it. When
  one of your servers has its own intro marker, that part isn't written: the other rules here decide, or the server
  keeps its marker.
- Online databases sometimes list the recap or a scene as the intro. When season audio hears the titles somewhere else
  and no two sources agree, season audio's intro is used if one of these is true:
  - the show's name is on screen during it, or in the 2 seconds after it;
  - the name isn't on screen in either place, at least three other episodes play the same sound, it starts 20 seconds or
    more into the file, and the listing doesn't overlap it;
  - one of your servers has its own intro marker that ends within 5 seconds of it, at least three other episodes play
    the same sound, it starts 20 seconds or more into the file, and the listing doesn't overlap it;
  - one of your servers has its own intro marker that ends within 5 seconds of it, and a single online database answers,
    with times that overlap it.

  An opening under 20 seconds at the very start of the file doesn't count here, and neither does one that a
  server's own marker contradicts. A file with an intro chapter doesn't use this rule.
- An online database can time a whole season on another release, for example one without the channel's logo at the start.
  When IntroDB or TheIntroDB lists an intro of the same length as season audio's, and at least two other episodes of the
  season are off by the same amount, the times season audio heard in your file are used. An intro under 20 seconds that
  plays at the same time in every episode can be a logo, so it doesn't count. Neither does a listing that another source
  agrees with, or any listing for a file with an intro chapter.
- A single answer decides alone only when it checks your file's own cut: credit text (credits) or season audio (intros). A
  lone IntroDB, TheIntroDB or SkipDB answer publishes an intro only when your files confirm it (see
  [Season audio](#season-audio)), and never credits. When season audio finds an opening of 10 to 20 seconds
  at the very start of the file, the show's name on screen, IntroDB, TheIntroDB or the show's other episodes have to
  confirm it.
- Answers fail the sanity checks if an intro runs to the end of the file, or credits start before the last 25% (or
  before your credits window, and never before the middle). A movie's credits can start at most 15 minutes before the
  end, or a tenth of the film if that is longer (or your movie window, if that is longer still). On an episode under 30
  minutes, credit text and an online database that agree on a credits start may place it anywhere in the part searched
  for credit text.
- An intro that starts after 35% of the file needs two separate proofs. It may end up to 5 seconds into the credits, and
  overlap the recap by up to 5 seconds. A recap that starts after 35% fails the sanity checks.
  - A proof is one of these: IntroDB or TheIntroDB (they count as one), SkipDB, the file's own "Intro" chapter, a
    server's own marker, the same sound in the show's other episodes (in at least three, or in two that have it as
    their own intro), or a title card with only the show's name on screen. An intro that rests on the card has to end
    at least 2 minutes before the credits.
  - Two answers whose starts and ends are both within 0.06 seconds count as one, because one database copied the other.
  - Such an intro also replaces an earlier one that rests on an intro chapter alone, or on a 10 to 20 second opening
    that season audio alone found.
- With **Keep Plex's** or **Keep Emby's** on, that server's own marker of a type stays unless it's impossible for the file
  (outside it, or under 3 seconds).
- If nothing clears the bar, nothing is written for that type. The file's other marker type is still sent, and you can add
  or adjust one in the Inspector.

Markers already on a Plex, Jellyfin or Emby server only confirm another source. They never publish on their own. They can
shorten a skip (a later intro start, an earlier credits end), or take an intro's start back to where another source has
it. When credits are already decided, credits a server marks again after a scene are added to them. The frames are
checked against a server's credits marks when the file is read, so marks a server adds after this app has found the
credits are used only as above until the file is read again. Plex keeps one
marker set per item, so when a Plex item has another version whose length differs from this file's by more than 2
seconds, that server's markers aren't used for this file. If you lose or reset the app's config folder, or remove and add the Plex server again, markers this app wrote to
Plex before that read back as Plex's own for those files. They can shorten a marker, be the second opinion that publishes
one, or keep one from being written. When you remove another plugin's markers from Jellyfin, use **Re-detect** on the file
so they stop counting.

A marker you lock is never replaced by detection. To let detection decide again, use **Back to automatic**. See
[Adjusting, adding and locking markers](#adjusting-adding-and-locking-markers).

<a id="where-to-look-for-credits"></a>**Advanced → Where to look for credits** (collapsed by default) sets how far from
the end of a file the on-screen credit text is searched for, separately for **TV episodes** and **Movies**. Each is
**Automatic** (at least the last 7½ minutes of an episode and 15 minutes of a movie or of a file that isn't recognised
as an episode, or the last tenth of a longer file) or 5, 10, 15, 20 or 30 minutes. Automatic fits nearly every library.
When credits are already rolling at the start of the window, the search reads back 2 minutes at a time, only as far as a
start could still be used: the last quarter of the file, and for a movie 15 minutes or a tenth of the file from the end,
whichever is longer (or your movie window, if that is longer still). When an episode's search finds no credit text but
an online database puts the credits start inside it, the 2 minutes around that start are read again at 2 frames a
second. If several databases have a start, they have to agree. IntroDB and TheIntroDB times may come from a release that
plays at the other speed (PAL against film), so on those files the same start adjusted to the file's speed is read too.
One decode stops after 10 minutes. A file that runs out of time is tried again the next day. Raise a window only if
credits are being missed because they start earlier than it reaches. A longer window takes longer to decode for every
file. Credits never start before the middle of the file. Changing a window reads files again on the new window (files on
Automatic are not read again). Locked markers are unaffected.

**TheIntroDB.** The source is off by default, and pasting your own free key is optional. The key is masked (`****`) everywhere it's shown or returned by the
API, and never logged. The usage line in Settings reads "N of today's lookups used · limit set by TheIntroDB". A key raises
the daily limit. When the limit runs out the line says so and, when TheIntroDB gives a reset time, shows it. Files checked without
TheIntroDB are tried again by the next Intro & Credits job that includes them after the limit resets. To choose when that
happens, create a schedule with **Intro & Credits** ticked under **Automation → Schedules**, with your preferred cron
expression and libraries. A show TheIntroDB has no entry for (talk shows, for example) is left alone for 7 days after 3 of its
episodes come back empty. After the 7 days the show is asked again, and 3 more empty episodes pause it again. The log says so
once per pause: "TheIntroDB has no entry for 3 or more episodes of \<show\> …". **Re-detect** in the Inspector always asks. For a show in DVD, absolute or another non-default episode order, TheIntroDB is asked only when your server has the episode's TheTVDB id.

**Sharing with TheIntroDB.** To send the times this app finds back to TheIntroDB, add your own TheIntroDB key under **Settings → Intro & Credits**, turn on TheIntroDB there, then turn on **Share times this app finds**. The switch is disabled until a key is saved and TheIntroDB is on. This app sends intro, credits, recap and preview times under your account, and only when TheIntroDB shows no times for that section. A section TheIntroDB has marked as none is not sent either. Each request carries the title's id, the times, and the file's length when it is between 5 minutes and 6 hours. For an episode it also carries the season and episode numbers and the episode order your server uses, and the episode's TheTVDB id. It never sends file paths, file names or server names.

Under **What to send**, pick one:

- **Times from chapters in the file, and times you set.** Chapter times wait 24 hours so you can fix them in the Inspector first. Times you set are sent at once.
- **Only times you set in the Inspector.**

This app never sends times that came from TheIntroDB, IntroDB.app, SkipDB, a server's own markers, or credit text and season audio alone. It also skips times you set that match another source's times, a file with more than one section of a type, a section that overlaps another section of the file, credits or a preview that start at 0:00, and a section outside what TheIntroDB takes. Every section must be at least 5 seconds long. An intro can be at most 5 minutes, a recap 20 minutes, credits or a preview 30 minutes. An episode is sent only when your server has a TheTVDB id for the episode and TheIntroDB matches your server's season and episode numbers to that same episode. Specials and files that hold more than one episode are never sent. A film is not sent when the ids in its folder name differ from your server's.

Sending happens at the end of each Intro & Credits job. Turning sharing on also covers files checked earlier, on the next job. The Inspector shows what happened to each type of a file, and the usage line under TheIntroDB in Settings reads "N sent today · N waiting · N already on TheIntroDB". A file that was already there, or that TheIntroDB matched to a different episode or title, is looked at again after about six months. When TheIntroDB's daily limit is reached, the rest are sent after it resets. The job log shows the reset time when TheIntroDB gives one. This app sends each section's times once. Times changed after that are not sent.

A database that had no entry for a file is asked again once that answer is 14 to 28 days old, by the next job that includes
the file. For regular re-checks, create a schedule with **Intro & Credits** ticked and set its cron expression (for example
`0 3 * * sun` for Sundays at 03:00 in the schedule's timezone). Each job reuses saved answers that are still current and asks
online sources again when their answers are due.

After an update that improves detection, choose **Redo them** on the card in the bell, or **Redo** under **Settings →
Intro & Credits** ([After an upgrade, will files be redone?](faq.md#after-an-upgrade-will-files-be-redone)). Locked
markers stay unchanged. A marker already on your servers that the new rules alone would leave out stays until a new
or changed answer disagrees with it. The log says "kept: published before a rule change". When a file is replaced by one of
the same length (within a second) and no source finds anything for a marker type in it, the marker you had keeps its place,
and the job log says "carried over from the file it replaced (same length)". A marker that only season audio or credit text
found is not kept if a newer version of that check reads the new file and finds nothing. Anything the new file's own
sources find is used instead, and a file of another length is decided from scratch.

### How it decides

These rules cover what the table and the list above leave open.

#### Agreement and order

- Once every marker type is settled by something other than chapters alone, season audio alone or what sources that
  disagree have in common, the sources after that are skipped as not needed. Your servers' own markers are always read.
- If SkipDB's credits disagree with a credits chapter, credit text is read too. If it agrees with SkipDB, those two decide.
  If not, the chapter stands.
- If two other sources (season audio can be one of them) agree on a different end for an intro chapter, season audio
  settles it. When it agrees with an online answer, those two replace the chapter. When it agrees with the chapter, the
  chapter stands. When it agrees with both, the one that ends first is used.
- If two other sources agree on a different start for a credits chapter, credit text settles it the same way.
- When the first intro chapter or the last credits chapter is contradicted and another chapter of that type has a source
  that agrees with it, that other chapter is used. If it touches the chapter before it (intro) or after it (credits) and
  that source covers both, they are used as one.
- For intros and credits, when agreeing sources contradict a chapter, or each other, and neither season audio nor credit
  text settles it, only what they have in common is used. An intro is the part they share, if it is at least 20 seconds
  long. Credits start at the latest start any of them gives. When one of your servers has its own marker for that type,
  nothing is written and the server keeps its marker.
- An intro and a recap that overlap by more than 5 seconds are both left out. A recap from the file's own chapters is left
  out alone, even when your servers already have it, if season audio and a second independent source have the intro. A
  recap you locked always stays. A 10 to 20 second opening never takes a recap's place.
- When a credits chapter is off the credit roll and no other source agrees with its start, the skip starts at the first
  credit text. It ends no later than the chapter does.
- When sources agree on an intro, it starts at the latest start that two of them give within 5 seconds of each other
  (IntroDB and TheIntroDB count as two here). If no two do, it starts at the latest start any of them gives.
- If that would leave less than 20 seconds, and season audio hears at least 20 seconds of titles that start more than 5
  seconds earlier, the intro starts where season audio's does.
- When sources agree on credits, the start comes from the first one in your order. Credit text supplies the start instead
  when the two are more than 5 seconds apart. On an episode, it also does when that first one is an online database that
  starts more than 1 second before credit text.
- IntroDB's and TheIntroDB's credits may end up to 5 seconds past the end of your file. The skip then stops at the end of the file.
- A lone SkipDB answer never publishes credits: they often start minutes before the real credit roll. Previous season
  audio never publishes alone either.

#### Server markers

- Once credits are decided, a server's own credits start can move this app's later: when it is more than 10 seconds after the
  decided start, and no server's marker covers that start or begins close to it. On an episode whose credits only online
  databases found, 5 seconds is enough. The job log then says "start moved to the server's own marker". Intro ends
  never move this way.
- Season audio and a server's own marker never confirm each other. When only those two have an intro and they disagree,
  the server keeps its own.
- Markers a Jellyfin or Emby plugin imported from an online database (an AniSkip importer, say) count with the online
  databases, not as a second opinion.
- Markers this app wrote never count as the server's own on Jellyfin, or on Emby while the Media Preview Bridge plugin is
  installed.
- Emby keeps each version's markers apart, so only the file's own version is read.

#### Credits over an episode's last scene

- When the last scene is still playing behind an episode's names, the skip starts after it. The app goes by people
  talking. With little talk, the skip moves only if the scene still shows a place seen just before the names, the names
  cover a small part of the picture, and at least 3 seconds of credits or logos follow. Names in Japanese, Chinese or
  Korean stay as they are there.
- When people talk through the scene and less than 3 seconds of credits or logos follow it, those names get no skip, and
  a credits chapter on that scene isn't used.
- Names on a plain panel beside the picture, or on a plain border around it, are credits even when people talk or sing
  in the picture. The skip starts where the panel appears.
- Names in Japanese, Chinese or Korean often run over an ending song, so their skip moves past a scene only when at least
  as much is left after it as the scene took.
- When more than 30 seconds of the episode follow it, a sign or caption in everyday English isn't taken for credits. If
  every audio track is tagged with a language written in Latin letters, text there counts only when it holds credit
  roles or a list of names.
- **Skip Credits** can still jump over a quiet closing scene that runs to the end of the file, holds one shot for more
  than 10 seconds, or moves to a new place as the names begin. It can also jump over any closing scene longer than 75
  seconds.

#### Season audio

Season audio compares an episode with the other episodes of its season. It finds intros up to 2 minutes long by itself.
Chapters and online databases can give intros up to 5 minutes long.

- It uses the video files in the same folder whose names carry the same season number. In a folder with more than 40 of
  them, it uses the 40 nearest by episode number.
- If a season is split across disks, the show's folders for that season on every disk of the library count as one season.
  Shows are told apart by the id in the folder name (`{tvdb-…}`, then `{tmdb-…}`, then `{imdb-…}`), or by the folder name
  when there is none. If one disk can't be read, season audio waits instead of deciding without it.
- It ignores studio and channel logos, rating cards and music under the cold open that repeat in every episode. A title
  card after the cold open that lasts only a few seconds gets an intro only when an online database lists it. An intro
  still playing 15 minutes into the file is left out rather than cut short, unless it is listed (see below).
- An opening of 10 to 20 seconds at the very start of the file can be the titles or a logo, so it needs confirming. A
  shorter one gets no intro. If the other episodes that could confirm it haven't been checked yet, the episode gets its
  intro the next time a job checks it. The opening counts as an intro when one of these is true:
  - IntroDB or TheIntroDB agrees with season audio or SkipDB on where it ends.
  - Season audio finds it, and at least one frame of it, or of the 2 seconds after it, shows the show's name and no other
    text. A channel's logo that stays on screen for 3 seconds without the name doesn't count as text. Most of a long
    name is enough. The name doesn't count in a promo that also names two other shows from your library.
  - Season audio finds it, and two other episodes of the season have the same opening. Each of those shows the show's name
    on screen, or has it listed by IntroDB or TheIntroDB.
  - Season audio finds it, and IntroDB or TheIntroDB lists an opening for this episode that ends up to 10 seconds later.
    The intro ends where season audio's does, or with a title card that follows it in that time and shows the show's or
    the episode's name. The episode's name is the words after its season and episode number in the file's name.
  - Season audio finds it, and two other episodes of the show play the same sound after an opening scene, at least 20
    seconds later than this episode does.
  - Season audio finds no intro, IntroDB or TheIntroDB lists an opening of 10 to 25 seconds for this episode, and two
    other episodes of the season play most of the same sound. The intro ends where that sound does.
- A listing of IntroDB or TheIntroDB that holds the whole of a confirmed opening and runs up to 15 seconds past it, at a
  title card after a channel's logo for example, doesn't count against it.
- When SkipDB lists such an opening with the same times as IntroDB or TheIntroDB (within 60 ms), one copied the other. If at
  least three other episodes of the season can be compared and none has that sound, the episode gets no intro.
- Title music can run on into the show. If an opening that starts in the first 30 seconds ends on a different picture in
  each episode, the intro can end at the last picture most of them share, within 8 seconds of where the music stops.
- In some shows a presenter talks over the titles, so episodes share only the first and last seconds of the sound. In
  others, a few episodes play a longer version of the titles. When season audio finds no other intro, or one without the
  show's name on screen that is a short opening or is listed elsewhere online, the worker reads more of the start of the
  video for the name. The titles count as an intro if:
  - they start in the first 30 seconds of the file and last at least 10 seconds;
  - two other episodes of the show share sound that ends at the same point. It can stop for up to 20 seconds and come
    back, if the break is equally long in each of those episodes;
  - the show's name is on screen where the shared sound ends. Without such a break, it must be the only text.
- When no episode shares both the start and the end of such titles, two can share the start and two others the end, up to
  3 seconds earlier or later. The show's name must then be the only text on screen.
- When the presenter talks over the end too, the other episodes of the season tell where the titles end. The intro starts
  where this episode plays the sound that at least two of them open on (three when a scene comes before it). Two of them
  must end their titles within 3 seconds of a moment when the show's name is on screen in this episode. The intro ends
  as the name leaves the screen.
- If that finds no intro either, season audio looks for titles that follow a scene in the first 10 minutes. A stretch of
  at least 6 seconds counts as the intro if two other episodes of the show start it in their first 75 seconds, and the
  show's name is on screen during it with no other text. Only the two stretches that the most episodes play are checked
  for the name.
- An intro that other episodes confirmed or told is compared with them again the next time the episode is checked. It
  stays as it was when fewer than two of them can be compared, or a disk of the season can't be read.
- An intro found by the show's name on screen is used only when the other sources don't settle on one. When they do,
  theirs stays as it is.
- When only an online database lists an intro, your files can confirm it in two ways:
  - two other episodes of the show play the same sound: at least half of what is listed, and 6 seconds or more. Titles at
    the very start of the file must share 20 seconds, because a logo or a warning can be listed there. When the titles
    play another song, it is enough that two episodes' intros are as long and end with the same sound at the listed end.
    A shorter sound of 3 seconds or more counts when most of the season's other episodes play it, at least three of them,
    and the listing starts 20 seconds or more into the file. When that sound runs past what is listed, the app compares
    30 seconds either side of the listing and uses all of the sound they share;
  - the show's name is on screen in this episode during what is listed, or just after it. The intro is then that title
    card. The worker reads those frames only when the sound doesn't tell.
- When an online database lists an intro after 35% of the file or past its first 15 minutes, or the file's "Intro"
  chapter lists one after 35% of the file, season audio also listens there, 30 seconds either side of the listing, in
  this episode and in the others of the season that list one. The intro is the part they share. If a listing with the same end starts later
  than the sound, the intro starts there.
- When nothing else gives an episode an intro, the show's other episodes can. It gets one if two of them already have an
  intro whose sound this episode plays in its first 10 minutes: at least half of it, and 6 seconds or more. A file that
  starts partway through the titles needs less: 6 seconds or more of their end, and a quarter of what it plays until then.
  So does a file that plays the titles straight through where those episodes have clips in the middle: 6 seconds or more
  of one part of the titles, and within 2 seconds of it 3 seconds or more up to their end.
  - An opening of under 20 seconds at the very start of the file doesn't count when it is only the first part of the
    intro in more of those episodes. It is usually a channel's promo.
  - The intros that count are those set by hand, from a chapter, from an online listing another source agrees with, of
    20 seconds or more, or that start 20 seconds or more into the episode. One found this way doesn't count for the next episode.
  - One online listing of another place doesn't stop it. Two listings, a chapter or a server's own marker do. So does
    an intro season audio found elsewhere in the file, when one of your servers has its own marker ending within 5
    seconds of it.
  - It takes an episode's intro from the episodes nearest to it, in any season. An episode checked before they have
    theirs gets its intro the next time a job checks it.
- When their sound isn't in the episode either, the worker compares pictures: a presenter can talk over the titles, or a
  release can have other music. The same intros of the same season count.
  - The episode gets the intro if it shows at least half the pictures of two of them and both end at the same point, or
    80% and 10 seconds or more of one. A match of under 20 seconds at the very start of the file doesn't count, because
    it is usually a logo.
  - Pictures shared with only one other episode of the season, with or without an intro, count when they last 8 seconds
    or more and the name of the show or of the episode is on screen during them or in the 3 seconds after. The intro
    then runs to the end of that title card.
  - The worker reads an episode's pictures once, from a minute before the season's earliest intro to a minute after its
    latest one, in the first 10 minutes at most.
- Some shows start their titles, play clips of the episode, then finish the titles, so a season's episodes share only
  the first part. When that part starts in the first 10 seconds of the file and lasts 10 to 20 seconds, the show's other
  seasons tell where the titles end. Everything up to there counts as one intro if:
  - at least two other seasons open with the first part and end the titles within 5 seconds of each other;
  - the titles go on within 20 seconds of the first part for at least 3 seconds, or straight on for at least 5;
  - the whole intro, clips included, lasts 20 seconds or more.
- Season audio can turn down the first part because too few episodes of the season share it clearly. The other seasons can
  still complete it when at least two other episodes share it and at least 5 seconds of clips follow it.
- Only the eight seasons nearest to the episode's own are compared. An episode checked before them gets its intro the next
  time a job checks it.
- A season can mix releases that play at slightly different speeds (European broadcasts, some web releases). Season audio
  matches them at the season's speed and publishes the intro in the file's own time.
- An episode that can't be fingerprinted (damaged audio, a stalled network read) is left out of the other episodes'
  matching for a day while the file stays unchanged. Its own check and **Re-detect** still try it.
- A new season's first episode has nothing to compare with yet, so it is compared with up to 4 fingerprinted episodes of
  the previous season. Their folder is named like a season (`Season 1` next to `Season 2`), or the show keeps all its
  episodes in one folder and their names carry the season number. The Inspector shows this as **Previous season audio**.
- Saved fingerprints take up to about 28 KB per episode. The app clears the fingerprints of files that are gone while their
  folder is still there. A file whose folder is missing (an unmounted library) keeps its fingerprint until it has been
  missing for 30 days.

### When nothing is found

If the sources can't settle an intro or credits, the app writes nothing for that type and the file shows **No markers
found** with the reason. If the job sent the file's other markers, the file shows **Markers written** instead, and its
reason in the Files panel names the missing marker and why. **Re-detect** in the Inspector asks every source again.
**Adjust** lets you place the marker by hand: **Add intro** or **Add credits** puts one on the timeline for you to drag.
Saving locks it, so later checks leave it alone.

### Adjusting, adding and locking markers

Open the file in the [Inspector](#inspector) (**Tools → Inspector**). **Adjust** appears once a job has checked the file and
read its length.

- **Adjust** opens under the Timeline with frames read straight from the video, one second apart, around each edge. Click
  the frame where an edge belongs, step it with **‹ 1s** / **1s ›**, or type the time. Credits (and a preview) can run to the
  end of the file or end earlier. **Save and send to …** saves, and **Cancel** throws the edit away. Only a marker outside
  the file, or one that ends before it starts, is refused.
- In Adjust, an intro or credits that nothing was found for has **Add intro** or **Add credits**. It starts from round times
  so they can't be mistaken for something the app found: an intro from 0:00 to 0:30, credits the last 60 seconds. Move its
  edges to where it really is.
- Saving locks. A saved marker is locked and published straight away to every server that has the file and has Intro &
  Credits on. Detection and later jobs leave it alone. Your times are saved before any server is contacted, so a server that
  fails can't lose your edit. When a server's row comes back waiting or failed, the save creates a High-priority Intro &
  Credits job for the file that sends your markers (it doesn't detect again). A save waits at most 8 seconds on each server
  and doesn't start a server it hasn't reached within 25 seconds. That row says "Couldn't publish to this server in time;
  the next Intro & Credits job publishes it". If a job is already running on the file, the row says "Intro & Credits is
  running for this file; the next job publishes your marker". Saving again before that job starts reuses it.
- **Lock** (beside Adjust) locks the times the app already decided, unchanged, and publishes them. It lists the times and
  where they go first (**Lock and send to …** / **Leave them as they are**). A type no server with Intro & Credits on can show is left out.
- **Back to automatic** replaces Lock once anything on the file is locked. It asks first, then drops the lock. Your times
  stay on the servers for now. The next check decides those types again and may move them, and **Re-detect** does that
  straight away. It publishes nothing.
- Your marker wins over **Keep Plex's** and **Keep Emby's**. The server's row says so, and the Inspector says it before you
  save.
- Recap markers a job decided, and preview markers you added, stay editable in Adjust. A preview marker comes only from
  your own edit: detection never makes one. Only Jellyfin shows recaps and previews. On Emby before 4.11.0.14, an
  edited credits end is accepted, but Emby's Skip Credits always skips to the end of the file, and the message after saving
  says so.

#### Season view

For a TV episode, the Inspector has a **This episode** / **Whole season** switch. **Whole season** lists the season's
episodes, each with its intro (blue) and credits (orange) drawn on one shared scale, the times, the sources behind them, a
lock icon when you locked one, and one dot per server (green: shows this app's markers, amber: waiting, red: failed, grey:
off, skipped or nothing sent yet). A season of more than 40 episodes lists the 40 nearest, and the header says so. An episode
with nothing found shows an empty dash (hover for the reason). Choosing a row opens that episode. **Whole season** reads only this app's own records, so a whole season loads at once. Use
**This episode** to see what a server shows right now.

**Publish N to M servers** (N is the number of episodes with a decided marker) creates a Normal-priority Intro & Credits job named `Intro & Credits: <show> · Season N` (or
`· Specials`) for exactly the listed episodes: decided episodes go to every server that doesn't show them yet, and the rest are
checked again. Clicking it again while that job is still pending or running reuses it. Searching for a show also lists every
episode of a season with its state, right in the search results.

### Plex: writing straight into Plex's database

Plex has no API or plugin system for markers, so this app writes them into Plex's own SQLite database. Plex doesn't support
this, so it's opt-in, with a one-time confirmation the first time you turn it on for a Plex server.

Requirements:

- The app must run on the same machine as Plex, or you run a Plex database node next to Plex. SQLite's write mode (WAL)
  doesn't work over a network filesystem, so a network-mounted database stays read-only. See
  [Plex on another machine](#plex-on-another-machine-the-plex-database-node).
- Map Plex's config folder into both containers from the identical host path. On unRAID, don't mix `/mnt/user` and
  `/mnt/cache` between the two containers. Both reach the same files, but the app proves it shares Plex's machine only if
  both open the database through the exact same path.
- Plex Pass is needed on the server and for viewers (or their Plex Home). Without it Plex hides all markers, even ones
  already in its database.
- The app is tested against Plex 1.43. If a Plex update changes the database's shape, the app stops writing and shows a
  message.

If Plex's own detection re-analyses an item, it can replace this app's markers. The next Intro & Credits job that checks the
file notices (see [Checking the servers still show them](#checking-the-servers-still-show-them)). Then the server's
**When Plex has its own markers** setting decides:

| Setting | What happens |
|---|---|
| **Use this app's markers** (default) | This app writes its markers again. |
| **Keep Plex's** | Plex's markers of that type stay, and the file's row says so, for example **Keeping Plex's credits**. The choice is per type: Plex's intro can be kept while this app's credits are still written. No job touches Plex's markers of that type, not even a forced **Re-detect**, until you switch the server to **Use this app's markers** or Plex no longer has markers of that type. |

With **Keep Plex's**, a file Plex already has its own markers of a type for isn't read again for that type. **Check servers**
still watches that marker. Once Plex no longer has it, or the server is switched to **Use this app's markers**, the file runs again. Markers
that are simply gone are written again either way. **Keep Plex's** keeps only markers that can be right for the file. When
every one of them starts or ends after the file does, or has no length, the file is read for that type and this app's markers
are written. Plex's marker is also kept when it shows markers of a type this app has no record of writing on that item, unless
they already match this app's. That covers markers from before Intro & Credits was turned on, markers Plex filled in after
this app removed its own, and markers on an item after the app's Intro & Credits data was reset. The app remembers what it
kept per Plex item.

Plex keeps an item's markers when its file is replaced, so they can be the old file's. A type counts as **made for an earlier
file** when Plex's database has no record of detecting it on the current file and its markers are older than that file. When
the new file gives an answer, this app's replaces Plex's marker. When it gives none, **Keep Plex's** keeps Plex's. The job
log marks those markers **(made for an earlier file)**, and the file's row says "Replaced Plex's intro: it was detected for
an earlier file". When Plex's database can't tell (busy, or an older Plex database node), every Plex marker counts as
before and the next job asks again.

A marker you adjust or lock in the Inspector is the exception. It is written over Plex's own markers of that type even on a
server set to **Keep Plex's**. Emby works the same way with **Keep Emby's**. **Back to automatic** drops the lock, and that
type goes back to the setting.

Don't turn off a library's own **Intro markers** or **Credits markers** setting (Edit library → Advanced). While it is off,
Plex hides every skip marker of that type in the library, this app's included. **Servers → Edit → Setup Health** shows such a
library under **Must fix** with a **Turn on** button. To stop Plex detecting on its own, set its server-wide **Generate intro
video markers** and **Generate credits video markers** (Settings → Library) to **Never** instead. Setup Health offers **Set
server-wide to Never** for that, except with **Keep Plex's**. See [Setup Health](guides/previews-readiness.md#intro-credits).

### Plex on another machine: the Plex database node

If this app and Plex run on different machines, run a **Plex database node** next to Plex, with Plex's config folder mounted.
Use the Linux image in [`nodes/plex-db/`](https://github.com/stevezau/media_preview_generator/blob/dev/nodes/plex-db/README.md)
(`ghcr.io/stevezau/plex-marker-agent`), the Windows build in
[`nodes/windows/`](https://github.com/stevezau/media_preview_generator/blob/dev/nodes/windows/README.md) or the macOS build in
[`nodes/macos/`](https://github.com/stevezau/media_preview_generator/blob/dev/nodes/macos/README.md). The app asks the node
to do the database write on Plex's machine. It is the only supported way to write markers to a Plex on another machine.
Without it that Plex stays read-only for markers. On one machine you need a node only when Plex is installed on Windows or
macOS and the app runs in Docker Desktop (see [Plex on another machine](#plex-on-another-machine)).

1. Run the node as its README says: the compose file, the settings (`NODE_KEY`, `PLEX_CONFIG`, `PUID`/`PGID`) and the key.
2. In the app, open **Settings → Nodes → Add node** and enter its address (for example `http://plex-host.lan:9494`) and key.
   See [Adding a node](#adding-a-node).
3. Open **Servers → your Plex → Edit → Connection → Plex database** and pick the node. The one-time database-write
   confirmation applies when you turn on Intro & Credits. Chapter thumbnails have their own opt-in under Processing and can
   use this node while Intro & Credits is off.
4. The node's card on the Nodes page shows its state (**Ready**, **Connecting…**, **Offline**, **Key refused**, **Update
   needed**, **Turned off**). The app refuses a node version it doesn't accept and says which side to update. On the server's
   **Connection** tab, a node that reports a new id and can't show it sits beside the same Plex shows **Not confirmed**. It
   gets nothing until you type its key again on its Settings tab.

For Intro & Credits, the node writes one item's marker rows into Plex's library database. A compatible node also supports
[chapter thumbnails](#plex-chapter-thumbnails), updating only existing chapter image references. It also writes
[loudness](plex-loudness-normalization.md) and [voice activity](plex-subtitle-auto-sync.md), and runs Library Health's
database counts. The app needs the node on version 1.3.0 or newer. It refuses a database that isn't on a local disk of
its own machine, a database schema it doesn't know, and a Plex with no marker list yet, with the same messages a
same-machine setup gives. While the node isn't answering, markers wait in this app and the next Intro & Credits job sends
them. Setup Health shows a row for it (see [Setup Health](guides/previews-readiness.md#intro-credits)).

### Jellyfin: the Media Preview Bridge plugin

Jellyfin has no core API for markers. The **Media Preview Bridge** plugin, the same one used for trickplay, also handles
markers. The Processing tab's status block shows whether it's installed, its version, and an **Install** / **Update** button
that works like the trickplay install. Markers show as Skip Intro, Skip Credits or Skip Recap, depending on what
was decided, and as Skip Preview for a preview you added in the Inspector.

### Emby: the Media Preview Bridge for Emby plugin

Emby has no API for markers, so a small Emby plugin, **Media Preview Bridge for Emby**, stores them and writes them as Emby's
own intro and credits chapter markers, next to the file's own chapters (which it never changes). It puts them back when a
"Replace all metadata" or "Search for missing metadata" refresh deletes them, stops showing them once the file is replaced by a
different file until this app sends markers for the new one, and forgets them when the item is removed from Emby.

The Processing tab shows whether the plugin is installed and its version. When Emby's plugin catalog lists the plugin,
**Install** installs it and restarts Emby. Otherwise the tab offers **Install by hand**: download the DLL for your Emby
version (`MediaPreviewBridge.Emby-4.11.dll` for Emby 4.11, `MediaPreviewBridge.Emby-4.10.dll` for Emby 4.10,
`MediaPreviewBridge.Emby-4.9.dll` for Emby 4.9) from the plugin's
GitHub release (tags `emby-plugin-v…`), rename it to `MediaPreviewBridge.Emby.dll`, copy it into Emby's `plugins` folder
(`/config/plugins` in the official Emby container) and restart Emby. The tab shows the plugin's version once Emby is
back. The API key or user this app uses for Emby needs administrator rights.

- On Emby 4.11.0.14 or newer with the newest plugin, the tab's **Can show** reads **Intro · credits**: the app sends the
  credits start and end, so a scene after the credits stays. Markers sent before the plugin could send the end get it from
  **Check servers**, without detecting them again.
- Older Emby has no credits end, and **Can show** reads **Intro · credits start**. Its Skip Credits button always skips to the
  end of the file, including any scene after the credits. The app still sends the decided credits start. When those credits
  end before the file does, the file's row and the Inspector's Emby card say **Emby skips to the end of the file**.
- Emby has no button for recaps or previews, so they aren't sent.
- **When Emby has its own markers** works like Plex's setting. Emby can have intro and credits markers of its own, from its
  intro detection (an Emby Premiere feature) or another plugin. **Use this app's markers** (the default) replaces them. **Keep Emby's**
  leaves a type Emby already has and sends this app's only for the other types. The row says so, for example **1 marker(s);
  keeping Emby's intro**, and the Inspector shows **Intro & Credits: keeps Emby's own**.
- Emby keeps each version of a video (a movie in two cuts, an episode with two releases) as its own item with its own
  chapters, so each version gets the markers decided for its own file. A file that Emby lists under another version's item
  isn't written: **This file is Emby item 55, another version of item 53; markers not written**.
- Emby only lets viewers skip intros when the Emby server has an active Emby Premiere key. Without one, Emby shows "Skip
  Intro" a few times and then asks for Premiere instead of skipping. The credits "Up Next" prompt works either way. The key
  is the server's, so it covers every user and app on that server. When the server has no key, the tab's amber **Emby
  Premiere** row says so.

### Multi-version Plex items

When a Plex item has more than one version (a movie in two cuts, an episode with two releases), Plex serves one marker set for
the whole item. A marker type shows up only once every version has a decided marker of that type and they agree within 2
seconds. A newly added version that isn't decided yet hides that item's markers on Plex until it catches up. Jellyfin and
Emby versions each get their own markers. The Inspector shows the version you opened, with a switch to the item's other
versions that are on this app's disk.

### Checking the servers still show them

A server can lose or change this app's markers without this app doing anything: Plex's own detection replaces them, and a
server that rescans a replaced file can drop them. So before a job reports a file **Up to date** on a server, it reads back
what that server shows and writes this app's markers again when they're gone or different. If that read fails, the file stays
**Up to date** for this job, and the job finishes with a warning such as **Couldn't check what 3 file(s) show on Home Plex**.

**Markers written** means the job changed what the server shows. **Up to date** means the server already showed exactly this.

After a webhook job publishes to a file that was replaced (same path, new file), servers often rescan it shortly after. The
job therefore creates one **Verify: …** job for those files. It waits three times the first retry delay (at least 10
minutes, and its row reads **Checking again in 10 min**) and then checks them again. It follows **Settings → Processing
options → Retry policy** (none when the retry count is 0). Only jobs for files a sender gave (webhooks and retries) queue
one. Manual, Inspector and library jobs don't. A Verify job holds at most 500 files and never queues another Verify. For
Jellyfin and Emby, a replaced file is always sent again when the plugin still holds the old file's size, even if the markers
are unchanged.

In the Inspector, **On your servers** says what each server shows viewers right now, for example **This app · intro
0:41-1:12 and credits 41:48 → end**. A server whose markers differ also shows **Intro & Credits: the next job replaces what
it shows** or **Intro & Credits: the next job adds them**, or **Intro & Credits: keeps Plex's own** (or Emby's) when the
server's own markers replaced this app's and that server is set to keep them. A file no job has looked at yet says **Not
checked yet** and lists what each server already has. **Check Intro & Credits now** checks it. The note **All versions of
this item share one set of markers** appears only on a Plex item with more than one version.

### Check servers

The checks above only run for files a job looks at. **Intro & Credits · Check servers** checks everything this app has
published. It runs by itself by default at 04:30 whenever Intro & Credits is on for a server, and waits while processing is
paused. Run it now from **Automation → Schedules** (the **Check servers** card, **Run now**) or with
`POST /api/markers/reconcile`. It runs at Low priority unless you pick another.

Check servers reads back every item whose last publish succeeded, on each server with Intro & Credits on, and sends this
app's markers again where they're missing or changed, unless that server is set to keep its own. Only one runs at a time.
Asking again while one is pending or running reuses it, with the message **A Check servers job is already pending**. When the
job already there is paused, the message is **A Check servers job is paused. Resume or cancel it on the Dashboard.** **Re-run**
on a finished Check servers job clears **Pause all**, as it does for any job. A marker you locked that a server didn't get is
published again on every job until the server has it. One job takes at most 500 files, and it warns **N more changed
file(s) are checked on a later run**. A job with nothing to fix finishes at once and logs **Every server checked still shows
what this app published**.
Check servers reads items 500 at a time, so progress moves. Pausing the job holds it until you resume. Only files whose
markers are gone or different, whose Plex item gained or lost a version, or that the server replaced with a new item go
through the normal rules again. A server set back to **Use this app's markers** gets this app's for the types it was keeping.

Items whose last publish failed (Plex's database still busy, a server that stopped answering) aren't read back. Their files
run again 1 day after the failure, then 2, 4, 8 and 16 days after each retry that fails too. After 5 retries they wait for
the next job that runs those files. For files with decided credits, Check servers also re-reads a server's own markers when
that server had none, because its own detection may have run since and can shorten this app's credits. It waits 1 day, then
2, 4, 8 and 16 days, and stops after 5 empty re-reads.

An item the server no longer has is dropped from the check without a message. If a file's row is **Waiting** because the server doesn't have it yet,
and the server confirms the item is gone, the file gets one retry job first. If that job is cancelled or fails, or retries
are off, nothing is dropped and the next run checks again. "Skipped Home Plex: …" means that server can't take markers.
"Couldn't check Home Plex" means reading it raised an error, or a Jellyfin or Emby server failed 20 reads in a row.

If the app restarts during a Check servers job, it continues with the files it had already listed and skips the ones it
finished. Old Check servers schedules are deleted at startup, with a warning in the log.

### Webhook follow-ups

A webhook creates each job its file needs when it arrives: previews, Intro & Credits, Plex loudness and Plex voice activity,
each only where that feature is on for the file's library, and none waits for another. A file no library holds (often a
missing path mapping) gets no job. Webhook activity shows it as ignored, and the log says why, with the path mapping it
likely needs. Each **Recently added** scan also creates a job of every other type ticked on its schedule, for the files it
finds.

The Intro & Credits job starts after the webhook delay, so the server can add the file first. A webhook pinned to one server
(`/api/webhooks/server/<id>`, or `?server_id=`), an Emby or Jellyfin webhook, a file a Recently added scan found on Emby or
Jellyfin, or a Recently added schedule pinned to one server publishes to that server only. Anything else goes to every
server with Intro & Credits on. The job runs at Normal priority, or at Low when incoming jobs run at Low.

If a file isn't on disk yet, a server hasn't indexed it, or Plex didn't answer its Plex Pass check, the job retries it with the
same backoff as previews (see [Retries and attempts](#retries-and-attempts)). It stays one row in the list: **Pending** with a
**Retry 1/5** chip, then **Running** while the retry checks the files still waiting. Files that were already done keep their
results. A retry resolves the path the sender gave again, so a file that landed on a different disk than the first mapped one
is still found. The row turns **Completed** once every file is in, or **Failed** when the retries run out with files still waiting
(the Files panel lists them). **Retry now** starts the waiting retry at once. A retry batch holds at most 500 files at a time.
A bigger backlog (a brand new library, say) is picked up on the next job.

A file that arrives while an earlier webhook's Intro & Credits job is still waiting joins it (up to 500 files) when it came
from the same sender or is in the same season, so a season pack becomes one Intro & Credits job. A new episode can change what
the season's other episodes should get. They are checked again when an Intro & Credits job or schedule includes them. Use
**Publish** in the Inspector's Season view to do that for one season at once.

### Reading an Intro & Credits job's log

A job starts with one line saying how many files it checks and why it ran: a webhook, a season job, a schedule, or a
Re-detect you asked for. Each step of each file is then logged as it happens. A file opens with a
line naming it, and every later line of that file starts with its title, so files checked at the same time can share the log.
Every line starts with its date and time in the container's local time (its `TZ`, or the `/etc/localtime` you mounted). This
is a film whose credit text a GPU worker read:

```
[2026-10-02 13:49:15] INFO - Intro & Credits job 524d043e started: 1 file, Plex webhook
[2026-10-02 13:49:15] INFO - Example Movie (2026): checking credits (films get credits only)
[2026-10-02 13:49:15] INFO - Example Movie (2026) · Checking chapters… none (asked now)
[2026-10-02 13:49:16] INFO - Example Movie (2026) · Checking SkipDB… no entry (asked now)
[2026-10-02 13:49:16] INFO - GPU Worker 1 (NVIDIA GPU) picked up: Example Movie (2026), checking credits
[2026-10-02 13:49:21] INFO - Example Movie (2026) · Credit text: credits start at 1:33:27 (5.6 s)
[2026-10-02 13:49:21] INFO - Example Movie (2026) · Decided: credits 1:33:27 to 1:37:25 (credit text)
[2026-10-02 13:49:21] INFO - Example Movie (2026) · [Plex] Added credits 1:33:27 to 1:37:25
[2026-10-02 13:49:21] INFO - Done: 1 file · 1 sent to Plex · 0 nothing found
```

- Each source you turned on gets one "Checking …" line with its answer, or why it wasn't asked. **(asked now)** means this job
  asked. **(saved \<date\>)** means it reused the answer stored that day.
- A source that wasn't asked says why: "not needed (already decided)", "skipped (daily limit reached)",
  "skipped (no data for this show; asked again after \<date\>)" or "not read (every server keeps its own credits)". A film
  leaves out IntroDB and season audio.
- **Decided** gives each type and the sources behind it, or the reason nothing was found. It says when frames or audio
  corrected a chapter or an online answer, for example "moved to the first credit card by credit text".
- Credit text logs "the file ends before its stated length (27:10 of 44:02 readable)" for a cut-short file, and "read on the
  CPU after the GPU read nothing" when the CPU read the ending instead.
- The result of a published preview for a cut-short file says where the file ends. Markers past that point are left out or
  shortened: on Plex by Plex's own length, elsewhere when the credits reader recorded the cut.
- Each server gets one line starting with its name: `[Plex] Added …`, `Replaced …`, `Already up to date`, `Kept Plex's own
  credits`, `Failed (…)`, `Waiting (…)` or `Not in Plex's library yet (…)` (the job tries it again).
- A file that failed has its lines as warnings, with the reason.
- A read that fails on a worker's GPU logs a warning with FFmpeg's last lines, then the worker reads the file again on the
  CPU.
- A file checked again with nothing to read and nothing new to send writes no lines. With the log level at **DEBUG** it
  writes one "done … (nothing new to send)" line.
- Files waiting for a retry get one line, for example "2 file(s) not in a server's library yet; retry 1 of 5 in 60s".
- A file that a newer one replaced gets "Skipped: replaced by a newer file".
- Every job ends with a totals line. It can end "· TheIntroDB skipped for 3 files".

### Troubleshooting Intro & Credits

Each server's **Edit → Processing → Intro & Credits** section checks whether that server can receive markers right now.
The first table covers what that check and Settings can report. The second covers what a file's row can say.

| What you see | What it means and what to do |
|---|---|
| Green badges and no warning banner | Everything needed to write markers checks out. Turn the server switch on if you haven't. |
| No status block, only the off switch ("Intro & Credits is off for this server") | Turn on "Send Intro & Credits markers to this server". |
| Plex: "Confirm the Plex database write to turn this on" | Writing needs a one-time confirmation per Plex server. Read the dialog and click "Enable for Plex". |
| Plex: amber banner "Can't reach Plex to confirm Plex Pass, so markers wait until Plex answers" | Plex is probably restarting or updating. Affected files show **Waiting** and are retried. |
| Plex: red **Not active** next to **Plex Pass** | Plex hides all markers without Plex Pass, even ones already in its database. Add Plex Pass to this Plex server. |
| Plex: "Plex's database is on a network share (…)" | SQLite's write mode doesn't work over NFS, SMB or CIFS. Run this app on the same machine as Plex, or run a [Plex database node](#plex-on-another-machine-the-plex-database-node) next to Plex. When the message says "where the Plex database node runs", the node's mount is the network share. |
| Plex: "…a filesystem this app doesn't recognise as a local disk (…); Plex stays read-only" | The app couldn't prove the folder is a real local disk. Check the mount, and open an issue if it is local. |
| Plex: "Plex is running, but not with the database file this app sees at …" | This Plex has a different copy open. Map Plex's config folder into both containers from the identical host path (on unRAID, the same `/mnt/cache` or `/mnt/user` path Plex uses). |
| Plex: "Plex doesn't have its database open through this folder right now…" | Start Plex and check the mounted path. Markers are written only while Plex is running. |
| Plex: "Plex hasn't created its marker tag yet…" | Run Plex's own intro or credits analysis once on any item, then check again. |
| Plex: "…data has an unknown shape; not writing markers." or "…more than one marker tag row…" | A Plex version this app doesn't recognise changed its database. Check for an app update and report your Plex version in an issue. |
| Plex: "Plex's database was busy (held by another program) for N s…" or "Another task is still using this Plex database…" | Plex itself (a big scan or database optimize) or a tool that writes to Plex's database (Kometa and the like) kept it locked longer than a job waits (up to 2 minutes, or 10 seconds on a GPU or CPU worker). Cancelling the job stops the wait within a second when this app opens Plex's database itself. Through a Plex database node, the node's own wait (up to 2 minutes) runs out first. Usually nothing to do: the job tries again on the retry schedule. If it keeps happening, schedule that tool outside your Intro & Credits jobs. |
| Plex: "This app (user N) can't write …" or "The Plex database node (user N) can't write …" | `PUID` or `PGID` doesn't match. Set this container's (or the node's) `PUID` and `PGID` to the user that owns Plex's files. |
| Plex: "… the folder is read-only." | Plex's config folder is mounted read-only (`:ro`) or doesn't allow writes. Mount it read-write. |
| Plex: "Disk full: Plex's database can't take any writes (…)." | Free up space on the disk that holds Plex's database. |
| Jellyfin or Emby: red "Not installed" badge with **Install** | The plugin isn't on this server. Click **Install**. Emby restarts, and the tab checks again after 20 seconds. |
| Emby: red "Not installed" with **Install by hand**, or "Media Preview Bridge for Emby isn't in the Emby plugin catalog yet…" | Emby's plugin catalog doesn't list the plugin yet, or didn't answer. Follow [the manual install](#emby-the-media-preview-bridge-for-emby-plugin), or try again once Emby answers. |
| Jellyfin or Emby: amber "Update needed" badge with **Update** | The installed plugin predates markers support. Click **Update**, or for Emby copy the newer DLL in by hand and restart Emby. |
| Jellyfin or Emby: "Can't reach this … server" or "Can't reach the Media Preview Bridge markers endpoint on this … server" | A connection problem. Confirm the server is up and reachable, then check again. |
| Jellyfin or Emby: "… rejected this server's credentials; reconnect it" | The stored API key or login no longer works. Reconnect the server from the **Servers** page. |
| Jellyfin or Emby: "… refused the Media Preview Bridge markers endpoint; this server's API key or user needs administrator rights" | Reconnect with an administrator account or API key. |
| Emby shows "Unlock Feature" on **Skip Intro**, and the tab's amber **Emby Premiere** row reads "Viewers can't skip intros…" | Emby only skips intros on a server with an active Emby Premiere key. Add one to the Emby server. The markers are written either way, and the tab notices the key within an hour. |
| Settings: **Matching audio across a season** shows "Not available" ("Needs an ffmpeg with the chromaprint muxer…") | This container's ffmpeg has no chromaprint (the arm64 image, or a custom ffmpeg). Use the amd64 Docker image. Every other source keeps working. A season audio intro can't be decided meanwhile, so nothing is written when the other sources can't settle it. |
| Settings: **Matching audio across a season** shows "ffmpeg didn't answer the check for the chromaprint muxer; it is checked again in 10 minutes" | ffmpeg timed out or couldn't start. Nothing to do. Saved season audio answers still count, and the check runs again after 10 minutes. |
| Settings: **On-screen credit text** shows "Not available" ("Needs ONNX Runtime and OpenCV…", "Needs the text detection model…" and similar) | The packages or model file are missing or damaged, which happens when running outside the Docker image, or the check timed out. Use the Docker image. Every other source keeps working. A timeout clears itself after 10 minutes. |
| Log: "Credit text detection on \<device\>: CPU (\<reason\>)" although this host has a GPU | The GPU can't run text detection (for example "Vulkan reports no hardware GPU"). In Docker, check the GPU is passed into the container the way previews use it. If the reason is "this app can't read credits on this type of GPU", there is nothing to fix. The arm64 Docker image always reads credit text on the CPU; a Mac's [native worker node](remote-nodes.md) uses its GPU. |
| Log: "Credits on \<device\>: read on the CPU until the app restarts…" (and a bell card "Credits are being read on the CPU") | This GPU read the accuracy-check test pictures differently from the CPU. Its workers read credit text on the CPU until the app restarts, and previews still use the GPU. If the log also mentions "GPU HANG", check the host's kernel log. On an Intel Tiger Lake or Alder Lake GPU, adding `i915.enable_guc=3` to the host's kernel options may fix it. On Unraid, add it to the `append` line of the flash drive's Syslinux config. On other Linux, put `options i915 enable_guc=3` in `/etc/modprobe.d/i915.conf` and rebuild the initramfs. Then reboot. When opening an issue, include the "Credit text details for a bug report" line. |
| Log: "Credits on \<device\>: the GPU crashed (…) while reading credits" | That file is read on the CPU and the GPU is tried again after a wait that doubles with each failure in a row, up to 10 minutes. If it keeps failing, check the host's kernel log (`dmesg`) and include the "Credit text details for a bug report" line in an issue. |
| Log: "Credits decoding on \<device\> doesn't match the reference decode…" | The GPU's decoded frames differ slightly from the CPU's, or it couldn't decode the test clip. Credits are still read on the GPU, and no fix is needed for the answers. For a decode error, check the GPU is passed into the container. If frames differ, open an issue with the line. |
| Log: "Couldn't compare credits decoding on \<device\> with the CPU…" | The CPU couldn't decode the test clip, or the check timed out, so the GPU wasn't compared. Credits are still read on the GPU. |
| Log: "Not fingerprinting \<episode\>: N earlier fingerprint ffmpegs are still stuck…" or "Not reading \<path\>: N earlier ffprobes are still stuck…" | Earlier reads stalled on the media mount. Check the mount (NFS or SMB) is responding. It clears on its own once the stuck reads finish, and the files are tried again on the next job. |
| "Couldn't check this server's Intro & Credits status" or "Couldn't read this server's Intro & Credits state (…)" | Reload the page and check the logs for the error named in the message. One server's failure never blocks the rest of the page. |

A file's row for one server (the job's Files panel, the Inspector) can also say:

| Message | What it means and what to do |
|---|---|
| **Waiting**: "Can't reach Plex to confirm Plex Pass" or "Not in this server's library yet" | The file is retried, up to your retry count. |
| **Waiting**: "Emby doesn't show which of this item's versions is this file yet…" | Wait while Emby scans. Otherwise fix the server's path mappings. |
| **Waiting**: "Another Intro & Credits job is running this file; this job tries again in a few minutes" | Two jobs have the same file. The retry runs it, and the log says "N file(s) not released by another job yet; retry 1 of 5 in 60s". If no retry is left, the worker waits up to 15 minutes for the other job, or not at all while that job is paused. |
| **Up to date**: "Keeping Plex's intro" (or credits), "Keeping Emby's intro" | The server is set to **Keep Plex's** or **Keep Emby's** and shows its own markers of that type. Switch it to **Use this app's markers** if you want this app's. The next job that checks the file writes them. |
| **Written**: "Replaced Plex's own marker. This server is set to keep Plex's, but a marker you adjust always wins." | You adjusted or locked that marker in the Inspector. Click **Back to automatic** there to get the server's own back. |
| Any row ending "…; Emby skips to the end of the file" | The credits end before the file does, and Emby before 4.11.0.14 has no credits end, so its Skip Credits skips to the end. Nothing to fix. |
| **Skipped**: "This server was removed", "This server is turned off on the Servers page", "Intro & Credits is off for this server", "This library isn't selected for Intro & Credits on this server" | A setting changed while the job ran. Turn it back on, then run the library or Re-detect the file. For a library, use the **Edit → Libraries → Intro & Credits** column. |
| **Skipped**: "This file is excluded on this server" | The file matches one of that server's exclude paths. Remove the exclusion if it's wrong. |
| **Failed**: "This file is Emby item 55, another version of item 53; markers not written" | The job found another version's item for this file. Check how Emby grouped this item's versions. |
| **Failed**: "Couldn't read this server's saved settings (…)" | Check the config volume and the log. The next job tries again. |
| **Failed**: "Plex's database was busy (held by another program) for N s; this job tries again in a few minutes" | The job's retry writes it. The log says "N file(s) not written to Plex's busy database yet; retry 1 of 5 in 60s". A file still refused after the last retry stays **Failed**, and Check servers tries it again the next day. |
| Job **Failed**: "All N file(s) weren't found on disk" | None of the job's files is on disk where the app looks. Open the Files panel for each file's reason. If the files should exist, check the disk is mounted and the server's path mappings. |
| **Not found**: "File not found on disk" | The file is gone from its library (a series removed by Sonarr, or an upgrade that renamed the file). Its markers, including ones you locked or edited, are kept. A file is not marked missing while its library's folder is missing, empty or not answering (an unmounted or stalled disk), or while a symlink is still at the path. If it comes back, the next job that sees it takes the mark off. A file moved to another folder (same size and modified time) keeps everything at its new path. |
| Job warning: "Couldn't share with TheIntroDB: it refused your key." | TheIntroDB turned down the key. Check the key under **Settings → Intro & Credits**, then run an Intro & Credits job. Times waiting to be sent stay queued. |
| Job warning: "Couldn't share with TheIntroDB: your TheIntroDB account is locked." | TheIntroDB locked the account the key belongs to. A new key won't help; contact TheIntroDB. Times waiting to be sent stay queued. |
| Job warning: "TheIntroDB's daily lookup limit was reached: N files were checked without it…", or a file reason ending "…; TheIntroDB not checked (daily limit reached)" | The daily limit ran out partway through the job. The warning says when the limit resets. After that, run an Intro & Credits job or create a schedule. Add your own TheIntroDB API key for a higher limit. |
| Evidence detail: "Couldn't read this server's plugins, so its markers aren't used" | A Jellyfin or Emby server's plugin list couldn't be read. Its markers are read again on a later job. |
| Evidence detail: "Markers on this server look imported from …; not a second opinion for that database" | That server's markers came from a plugin that imports a skip database, so they don't confirm that database's own answer. Expected. |

Per-file job outcomes use these labels in the job list and Files panel: **Markers written** (the job changed what a server
shows), **Up to date** (every server already showed this), **Waiting** (a server hasn't indexed the file yet, or Plex didn't
answer its Plex Pass check), **Skipped** (the server can't take markers right now, a setting changed while the job ran, or
the file is a trailer or other extra), **No markers found**, and **No server with Intro & Credits on**. When a file's servers
end differently, the file shows the one that still needs something: **Failed**, then **Waiting**, then **Markers written**,
then **Up to date**. Each server's own result is on the file's row. Under a job's per-server results, **Decided by** counts how
many files each source decided, per marker type. See [Decided-by counts](reference.md#decided-by-counts).

> [!NOTE]
> Rolling back to a version before Intro & Credits needs an extra step. See
> [Rolling back to a previous version](#rolling-back-to-a-previous-version).

---
## HDR & Dolby Vision

HDR previews are tone-mapped to SDR (standard dynamic range) automatically, so they aren't washed out or black. Most HDR
formats need nothing from you. The tricky case is Dolby Vision Profile 5 (4K Dolby Vision rips with no HDR10 fallback
layer). The one setup step you may need is on NVIDIA; see the warning below.
[HDR and Dolby Vision thumbnails](hdr-dolby-vision-thumbnails.md) has the full explanation.

| Format | What happens |
|--------|--------------|
| HDR10, HLG, HDR10+ (without Dolby Vision) | Tone-mapped to SDR with the algorithm you choose (default: Hable). |
| Dolby Vision Profile 7/8 (with HDR10 fallback) | The HDR10 fallback layer is tone-mapped with hardware decode. No Vulkan needed. |
| Dolby Vision whose video declares an SDR curve (such as BT.709), not Profile 5 | Processed as plain SDR, with no tone mapping. |
| Dolby Vision Profile 5 (no fallback layer) | Handled per GPU vendor (see below). NVIDIA uses CUDA and Intel uses OpenCL; other paths and the fallbacks use a working Vulkan driver. |

### Tone-map algorithm

The algorithm compresses HDR's brightness range into SDR. The default suits almost everyone. Change it only if your HDR
previews look too dark or tinted. Set it in **Settings → Processing options → Thumbnails → HDR tone mapping**. Options:
`hable` (default), `reinhard`, `mobius`, `clip`, `gamma`, `linear`. If HDR previews look too dark, try `reinhard`.

### Dolby Vision Profile 5

Profile 5 has no HDR10 fallback layer, so the standard tone-mapping path can't read it. The app picks the right path for
your GPU:

| Vendor | Notes |
|---|---|
| Intel iGPU / Arc | Uses OpenCL tone mapping (Jellyfin's Dolby Vision patch), which needs no Vulkan. |
| NVIDIA | Uses CUDA when the container's FFmpeg has CUDA tone mapping with Dolby Vision support, as the FFmpeg in this app's image does. Falls back to Vulkan. See the warning below. |
| AMD Radeon | Untested. |
| Apple silicon (macOS worker node) | Uses VideoToolbox tone mapping in the FFmpeg the installer brings, on the node's GPU only. A CPU worker on the node fails Profile 5 files. If that FFmpeg is missing, Profile 5 files fail and the log says to run `install-worker.sh` again. |
| CPU only | No hardware Vulkan, so previews come out with a green and purple tint. |

The container re-adds DRI symlinks that NVIDIA's runtime hides from an Intel iGPU, and on hosts with two GPUs it retries up
to four Vulkan setups to force NVIDIA. Log lines about DRI symlinks or Vulkan probe retries are these.

> [!IMPORTANT]
> NVIDIA users: set `NVIDIA_DRIVER_CAPABILITIES=all` (or include `graphics`).
>
> When CUDA tone mapping fails for a Dolby Vision Profile 5 file, the app retries it with the NVIDIA Vulkan driver, and
> NVIDIA's container toolkit loads that driver only when the `graphics` capability is declared. An FFmpeg without CUDA
> tone mapping needs it for every Profile 5 file. Without `graphics`, those files can't be tone-mapped and their previews
> come out with a green and purple tint.
>
> To fix it, add `-e NVIDIA_DRIVER_CAPABILITIES=all` to your `docker run` command (or the `environment:` block of your
> compose file) and restart the container. For minimum privilege, `compute,video,utility,graphics` also works.
>
> If the banner says none of NVIDIA's graphics driver files are in the container, see
> [NVIDIA graphics files missing from the container](hdr-dolby-vision-thumbnails.md#nvidia-graphics-files-missing-from-the-container).

---

## Troubleshooting

| Symptom | Likely cause | Fix |
|---------|--------------|-----|
| Job **Failed** (red): "N of M item(s) weren't found on disk. See each file's reason in the Files panel." | No file of the job got a preview and some weren't on disk where the app looks: files deleted or renamed since the server scanned, a path mapping mismatch between a media server and this container, or a disk that isn't mounted. | Open the Files panel for each file's reason. If the files should exist, check the disk is mounted and the server's [Path mappings](reference.md#path-mappings). Each Plex, Emby and Jellyfin entry has its own list. |
| Job **Completed with warnings** (amber): "N file(s) partly failed" | At least one server got the result for these files and another server failed. This goes for previews, Intro & Credits, loudness and voice activity. | The Files panel lists them as **Partly failed**. Open a file to see which server failed and why. |
| Job **Completed with warnings** (amber): "N file(s) weren't found on disk" | Some files weren't on disk and the rest were fine, so the path mappings work. Usually files were deleted or renamed since the server last scanned. | The Files panel lists them as **Not found**. If the files should exist, check the disk is mounted. |
| `GPU permission denied` | The container user can't access the GPU device files. | Set `PUID` and `PGID` to a user with GPU access. On Unraid use `PUID=99` and `PGID=100`. |
| Files fail with "The Plex config folder has no Media/localhost folder", or a write to it is refused | The mount is wrong or read-only, or the Plex config folder path on the **Servers** page doesn't match it. Only that server's previews fail. | Confirm the mounted `/plex` path contains `Cache`, `Media` and `Metadata` (`ls -la "/path/to/Library/Application Support/Plex Media Server"`). Setup Health shows this per Plex server. |
| Files fail with "isn't Jellyfin's config folder, or it isn't mounted" | Jellyfin stores trickplay off the media drive and its config folder isn't mounted at the path on the server's **Connection** tab. Only that server's previews fail. | Mount Jellyfin's config folder read-write and check the path. |
| `Connection failed` on a server card | Wrong URL, unreachable host, or wrong token. | Use the server's IP address (not `localhost` in Docker), check the server is running, and test the URL and token with curl. The job log reports a Plex outage once, then stays quiet until it logs "Plex is reachable again". |
| Job waits for workers | No compatible enabled group, outside group hours, unavailable GPU, or compatible workers busy. | Read the waiting reason. In **Settings → Workers**, check job permissions, hours and hardware. Loudness and voice activity need a CPU device. Busy workers finish their current files, and outside-hours jobs start at the next opening. |
| Notification **Worker groups switched off** | A worker group typed into `settings.json` has a value this app can't use. | The card names the group and what is wrong. Its settings stay in `settings.json`; add the group again under **Settings → Workers**. |
| Job shows **Waiting to start** | Three other jobs are loading and listing their files. | It starts as soon as one of them has listed its files. A High-priority job goes first. Also check whether Pause or a job pause is holding it. |
| Job shows **Waiting for a free worker** | Every worker that handles this job type is busy, or the job is paused. | It starts when one frees up. Add workers or turn on a worker group for this job type under **Settings → Workers**, or **Resume** the job. |
| Webhook returns `401` | The token is wrong or missing. | In Sonarr or Radarr webhook settings, leave **Username** empty and put your access token or webhook secret in **Password**. |
| Webhook test passes but imports don't create jobs | The wrong events are on, or webhook processing is off. | Turn on **On Import** (Radarr) or **On File Import** (Sonarr), and check **Enable webhook processing** is on (**Automation → Triggers**). |
| Log warns `Webhook from sonarr: ignored '…': the payload didn't carry a file path` | The sender's payload has no file path: no `episodeFile`, no `episodeFiles[]`, no `filePath`. | Check the sender posts Sonarr's standard webhook body. A custom template or a proxy that rewrites the body must keep `episodeFile.path` (or `series.path` plus `episodeFile.relativePath`). |
| New files are imported but previews aren't generated | The media server hasn't indexed the file, or the library path mapping is wrong. | Raise **Delay before processing**, and check the file's library is selected on the server (**Servers → Edit → Libraries**) and its path mapping. |
| Job warning: "N file(s) still need attention after N retries, so no more retries are queued. The next scheduled scan will pick them up." | The media server hadn't added the file to its library by the last retry. | If you have a scheduled scan, it picks the file up once the server has it. Otherwise raise **Retry count** or **Initial retry delay** (**Settings → Processing options → Retry policy**), or check the file is under a library folder the server scans. |
| Radarr or Sonarr can't reach the webhook URL | Network routing or hostname issue. | Use the host IP or a reachable Docker hostname (not `localhost`), then check the firewall and port `8080`. |
| New jobs start after I paused | **Pause** wasn't used, or the page hasn't refreshed. | Use **Pause** in the **Workers** header. It is saved and stops files in progress. Reducing a worker group or closing worker hours instead lets current files finish. |
| Dolby Vision Profile 5 previews have a green and purple tint, and the log warns that no working Vulkan device was found | The file was tone-mapped on a path that needs Vulkan (the CPU, AMD, or NVIDIA without CUDA tone mapping) and the container can't reach a hardware Vulkan device, so the app extracts plain frames. | Pass an iGPU to the container with `--device /dev/dri:/dev/dri` (Intel or AMD). For NVIDIA set `NVIDIA_DRIVER_CAPABILITIES=all`, and if the previews are still tinted, also start the container with `--runtime=nvidia`. |

### Debug logging

For a persistent problem, open **Settings → Logging**, set **Log level** to `DEBUG`. It applies at once. You can
also set `LOG_LEVEL=DEBUG` as an environment variable (it is read once, on first start).

---

## Back up and restore

**Settings → Backups → Full backup** has two buttons.

- **Download backup** saves one zip of your settings, schedules, webhook history, access token and Intro & Credits data. Job
  history, logs and caches aren't in it.
- **Restore from backup** takes such a zip and puts its files back. Your current files are backed up first, so you can undo
  it from the **Backups** list on the Settings page. Restart the container to finish: the Intro & Credits data goes back in
  when it starts.

The zip holds the tokens this app uses to reach your servers, your access token and your webhook secret. Store it where only
you can read it. After a restore, you, your scripts and your webhooks need the access token from the backup, unless `WEB_AUTH_TOKEN`
is set.

To restore on a new install, finish the setup wizard first, then restore over it.

## Rolling back to a previous version

Going back to an older version is manual. A version can't read settings saved by a newer one, and it refuses to start
against them rather than lose data. To revert from a release that changed the settings format:

1. Stop the container.
   ```bash
   docker stop media-preview-generator
   ```
2. Restore the backups from your config volume. Before each save, the app copies the JSON file it is about to change to
   `<file>.<timestamp>.bak` next to it, for example `settings.json.20261002-071500.bak` (UTC). An upgrade that changes the
   settings format copies `settings.json` before it starts, and the **Settings migrated** notice names that copy. Use the
   newest backup from before the upgrade:
   ```bash
   cd /your/config/dir
   ls settings.json.*.bak                                # find the one from before the upgrade
   cp settings.json.<timestamp>.bak settings.json        # required
   cp schedules.json.<timestamp>.bak schedules.json      # if you use Schedules
   ```
   The newest 10 backups of each file are kept by default (**Settings → Backups**), so copy the pre-upgrade one somewhere
   safe if you may roll back later. The app only removes backups it made itself. `jobs.db` has no such backup. To recover an
   older job database, restore your full config-volume snapshot.
3. Start the older app version that wrote those files.
   ```bash
   docker run ... your/image:older-tag
   ```

> [!WARNING]
> **Rolling back to a version from before Intro & Credits existed.** The older version doesn't know Intro & Credits jobs. It
> runs a leftover Intro & Credits job as a full preview scan of that job's libraries. Before you stop the container,
> cancel every pending or running Intro & Credits job on the Dashboard. This only stops that scan. It doesn't restore
> markers already written to Plex, Jellyfin or Emby, and the older version can't write or read them either way.
>
> The older version also runs each Intro & Credits schedule as a full preview scan on every tick. While the newer version is
> still running, open **Automation → Schedules** and delete (or disable) every schedule with the **Intro & Credits** badge.
> Editing `schedules.json` by hand isn't enough, because the older version also starts the jobs stored in `scheduler.db`. Then keep the current `schedules.json`: in step 2, don't restore a
> `schedules.json` backup from before that change, or the schedules come back.
>
> An older version can't open the Intro & Credits database after it was upgraded and logs "markers.db was created by a newer
> version". Your settings and previews are unaffected. Before upgrading it, the app copies it once to `markers.db.pre-v4.bak`
> in `/config`. To roll back, stop the container and put that copy back as `markers.db`. What Intro & Credits stored since the
> upgrade is lost with it.

> **Multi-server installs.** A multi-server install can't go back to a single-server release without losing the second and
> third servers' settings, because the newer settings hold data the older release can't represent. The older release refuses
> to start against a newer `settings.json`, and its log message says where the backups are.

---

## Support

Open a [GitHub issue](https://github.com/stevezau/media_preview_generator/issues).

---

[Back to Docs](README.md) | [Main README](https://github.com/stevezau/media_preview_generator/blob/dev/README.md)
