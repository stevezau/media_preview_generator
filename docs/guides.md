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

Intro & Credits creates Skip Intro and Skip Credits markers for Plex, Jellyfin and Emby. Each file is checked once, and the
markers go to every server that has it. Nothing is written for a marker type the evidence doesn't support.
[Skip intro and credits](skip-intro-credits.md) explains the feature, and the [reference](reference.md#intro--credits) has
every setting.

### Turning it on

1. Choose what to find and where to look under **Settings → Intro & Credits**. These settings are shared by every server.
   **What to detect** has **Intros** (TV episodes), **Credits** (TV episodes and movies) and **Recaps** (Jellyfin only, off
   by default).
2. Turn on **Servers → (server) → Edit → Processing → Intro & Credits → Send Intro & Credits markers to this server**. It is
   off for every server until you do. Plex needs [database access](#plex-writing-straight-into-plexs-database). Jellyfin and
   Emby need a plugin ([Jellyfin](#jellyfin-the-media-preview-bridge-plugin),
   [Emby](#emby-the-media-preview-bridge-for-emby-plugin)).
3. On the server's **Libraries** tab, switch on the libraries in the **Intro & Credits** column. It is separate from the
   **Previews** column. Sports libraries start off. Plex Photo libraries aren't supported.

Turning the server switch off, or revoking the Plex database-write confirmation, applies at once, also to a running job.

### Sources and the publish rule

**Settings → Intro & Credits → Where to check** lists the sources in the order they're checked. Drag to reorder.

| Source | What it needs and what it's good for |
|---|---|
| Chapters inside the file | Free, and exact when present. |
| TheIntroDB | Online, TV and movies. Off by default. Works without a key (500 lookups a day). Your own free **API key** raises that. See [TheIntroDB](#theintrodb). |
| IntroDB.app | Online, no key. TV only. |
| SkipDB | Online, free. Counts only an answer matched to your file's length. |
| Matching audio across a season | TV intros. Finds the theme tune a season's episodes share, so it covers shows no database has. Uses the CPU on the worker that runs the file. Needs an ffmpeg with chromaprint, which the amd64 Docker image has. |
| On-screen credit text | Finds the credit roll from text near the end of the file. Runs on a GPU worker's GPU when it passes a quick self-test, otherwise on the CPU. |
| Markers already on your servers | A second opinion only. |

On-screen credit text is weaker on TV recordings with a channel logo or other graphics (it can skip into the story), can put
credits on sports broadcasts, and gives no answer when text stays on screen through most of the ending (a burnt-in
timecode). A download cut short isn't read again until it changes. A file that times out waits a day, unless it changes or
you **Re-detect** it.

### How it decides<a id="agreement-and-order"></a>

Intros, credits and recaps are each decided on their own. A marker is published when one of
these is true:

- A chapter in the file has it, and no two other sources agree on something different. On a TV episode a chapter named
  `Ending` counts as credits. On a movie it doesn't. `End` alone never counts. An intro chapter far longer than the rest of
  the season's needs another source to agree.
- Two independent sources agree: intro ends within 5 seconds, or credits starts within 10 seconds. IntroDB and TheIntroDB
  count as one. The source higher in your order usually supplies the times.
- One source that reads your file has it: on-screen credit text (credits) or matching audio across a season (intros). A
  very short opening at the very start of the file (10 to 20 seconds) also needs the show's name on screen, an online
  database or the show's other episodes to confirm it.

IntroDB, TheIntroDB or SkipDB alone never publish credits. An intro listed by one of them alone needs your files to confirm
it (see [season audio](#season-audio)). A marker is also left out when it can't be right: an intro that runs to the end of
the file, credits before the last quarter (unless your [window](#where-to-look-for-credits) reaches further), or an intro
starting after 35% of the file without two separate proofs.

When sources that agree contradict each other or a chapter, and neither season audio nor credit text settles it, only the
part they share is used (the latest start for credits).
If a server already has its own marker of that type, nothing is written and the server keeps it.

A marker you lock is never replaced by detection ([Adjusting, adding and locking markers](#adjusting-adding-and-locking-markers)).

#### Server markers

Markers already on a server never publish on their own. They confirm another source (season audio excepted), can shorten a
skip, and can move a credits start later. Credits a server marks again after a scene are added.

A Plex item's markers aren't used for a file when the item has another version more than 2 seconds longer or shorter. If you
reset the app's config folder, or remove and add a Plex server again, markers this app wrote earlier count as Plex's own.
After removing another plugin's markers from Jellyfin, **Re-detect** the file.

#### Credits over an episode's last scene

When the last scene is still playing behind an episode's names, the skip aims to start after it. **Skip Credits** can still
jump over a quiet closing scene that runs to the end of the file, or one longer than 75 seconds. If a scene follows the
credit roll, the skip stops at the last credit.

#### Season audio

Season audio compares an episode with the video files of the same season in its folder (split seasons on several disks
count as one). It finds intros up to 2 minutes long; chapters and online databases can give up to 5 minutes. It also
confirms an intro that only an online database lists.

- A new season's first episode is compared with a few episodes of the previous season. The Inspector shows **Previous season
  audio**, which never publishes on its own.
- An episode can get its intro on a later job, once other episodes have been checked. **Publish** in the
  [Season view](#season-view) checks a whole season.
- An intro still playing 15 minutes into the file is left out unless it is listed.
- Saved fingerprints take up to about 28 KB per episode.

#### Where to look for credits

**Advanced → Where to look for credits** sets how far from the end of a file credit text is searched for, separately for
**TV episodes** and **Movies**: **Automatic**, or 5, 10, 15, 20 or 30 minutes. Automatic reads at least the last 7½ minutes
of an episode and 15 of a movie (the last tenth of a longer file), then further back while credits are still rolling. Raise
it only if credits start earlier than that. A longer window takes longer for every file, and changing it reads files on that
window again. Locked markers don't change.

#### TheIntroDB

The key is masked (`****`) and never logged. Settings shows "N of today's lookups used". When the daily limit runs out,
files checked without TheIntroDB are tried again by the next Intro & Credits job after it resets. A show TheIntroDB has no
entry for is left alone for 7 days after 3 of its episodes come back empty. **Re-detect** always asks. For a show in DVD,
absolute or another non-default episode order, it is asked only when your server has the episode's TheTVDB id.

##### Sharing with TheIntroDB

Add your own key, turn TheIntroDB on, then turn on **Share times this app finds**. This app sends intro, credits, recap and
preview times under your account, only where TheIntroDB shows no times for that section. Each request carries the title's
id, the times and the file's length (when between 5 minutes and 6 hours), and for an episode the season and episode numbers,
your server's episode order and the TheTVDB id. It never sends file paths, file names or server names.

Under **What to send**, pick one:

- **Times from chapters in the file, and times you set.** Chapter times wait 24 hours so you can fix them in the Inspector
  first. Times you set are sent at once.
- **Only times you set in the Inspector.**

Times from other sources (TheIntroDB, IntroDB.app, SkipDB, a server's markers, credit text, season audio) are never sent,
including times you set that match them. TheIntroDB takes sections of at least 5 seconds: intros up to 5 minutes, recaps
up to 20, credits and previews up to 30. Specials and multi-episode files are never sent.

Sending happens at the end of each Intro & Credits job, once per section: later changes aren't sent. The Inspector shows
what happened to each file, and Settings reads "N sent today · N waiting · N already on TheIntroDB".

#### Checking again

A database that had no entry for a file is asked again after 14 to 28 days, by the next job that includes the file. For
regular re-checks, create a schedule with **Intro & Credits** ticked under **Automation → Schedules**.

After an update that improves detection, choose **Redo them** on the card in the bell, or **Redo** under **Settings → Intro &
Credits** ([After an upgrade, will files be redone?](faq.md#after-an-upgrade-will-files-be-redone)). Locked markers stay
unchanged.

When a file is replaced by one of the same length and no source finds a marker in the new one, the old marker stays.

### When nothing is found

The app writes nothing for that type. The file shows **No markers found** with the reason, or **Markers written** when the
other type was sent, with the reason in the Files panel. To fix it:

- **Re-detect** in the [Inspector](#inspector) asks every source again. **How it was decided** there shows what each found.
- **Adjust** lets you place the marker by hand (see below).

For a wrong marker, adjust it in the same place, or use the Inspector's **Reset** menu.

### Adjusting, adding and locking markers

Open the file in the [Inspector](#inspector) (**Tools → Inspector**). **Adjust** appears once a job has checked the file.

- **Adjust** shows frames from the video, one second apart, around each edge. Click the frame where an edge belongs, step
  with **‹ 1s** / **1s ›**, or type the time. **Save and send to …** saves, **Cancel** discards.
- **Add intro** and **Add credits** appear for a type nothing was found for. Move the edges to where it really is.
- Saving locks the marker and publishes it to every server that has the file and has Intro & Credits on. Jobs leave it
  alone. Your times are saved even if a server fails; a High-priority job then sends them.
- **Lock** (beside Adjust) locks and publishes the times the app already decided.
- **Back to automatic** drops the lock. The next check, or **Re-detect**, decides those types again.
- Your marker wins over **Keep Plex's** and **Keep Emby's**.
- Detection never makes a preview marker; you can add one. Only Jellyfin shows recaps and previews.

#### Season view

For a TV episode, the Inspector has a **This episode** / **Whole season** switch. **Whole season** lists the season's
episodes with their intro (blue) and credits (orange), the sources, a lock icon when you locked one, and one dot per server
(green: shows this app's markers, amber: waiting, red: failed, grey: off, skipped or nothing sent yet). It shows this app's
records. Use **This episode** to see what a server shows now. A season of more than 40 episodes lists the 40 nearest.

**Publish N to M servers** creates a job for the listed episodes: decided ones go to every server that doesn't show them
yet, and the rest are checked again.

### Plex: writing straight into Plex's database

Plex has no API or plugin system for markers, so this app writes them into Plex's own SQLite database. Plex doesn't support
this, so it's opt-in, with a one-time confirmation the first time you turn it on for a Plex server.

Requirements:

- The app must run on the same machine as Plex, or you run a [Plex database node](#plex-on-another-machine-the-plex-database-node)
  next to Plex. SQLite's write mode (WAL) doesn't work over a network filesystem, so a network-mounted database stays
  read-only.
- Map Plex's config folder into both containers from the identical host path. On unRAID, don't mix `/mnt/user` and
  `/mnt/cache` between the two containers. Both reach the same files, but the app proves it shares Plex's machine only if
  both open the database through the exact same path.
- Plex Pass is needed on the server and for viewers (or their Plex Home). Without it Plex hides all markers, even ones
  already in its database.
- The app is tested against Plex 1.43. If a Plex update changes the database's shape, the app stops writing and shows a
  message.

Don't turn off a library's own **Intro markers** or **Credits markers** setting (Edit library → Advanced). While it is off,
Plex hides every skip marker of that type in the library, this app's included. **Servers → Edit → Setup Health** shows such a
library under **Must fix** with a **Turn on** button. To stop Plex detecting on its own, set its server-wide **Generate intro
video markers** and **Generate credits video markers** (Settings → Library) to **Never** instead
([Setup Health](guides/previews-readiness.md#intro-credits)).

If Plex's own detection re-analyses an item, it can replace this app's markers. The next Intro & Credits job that checks the
file notices. Then the server's **When Plex has its own markers** setting decides:

| Setting | What happens |
|---|---|
| **Use this app's markers** (default) | This app writes its markers again. |
| **Keep Plex's** | Plex's markers of that type stay, also through **Re-detect**, until you switch to **Use this app's markers** or Plex no longer has them. This app still writes the types Plex has none of. |

With **Keep Plex's**, Plex's markers are still replaced in two cases: they can't fit the file (they run past its end, or
have no length), or they were detected for an earlier file at that path and this app has an answer for the new one. A marker
you adjust or lock in the Inspector is also written over Plex's. Emby works the same way with **Keep Emby's**.

### Plex on another machine: the Plex database node

If this app and Plex run on different machines, run a **Plex database node** next to Plex, with Plex's config folder mounted.
Without it that Plex stays read-only for markers. On one machine you need a node only when Plex is installed on Windows or
macOS and the app runs in Docker Desktop (see [Plex on another machine](#plex-on-another-machine)).

1. Run the node as its README says: the Linux image in
   [`nodes/plex-db/`](https://github.com/stevezau/media_preview_generator/blob/dev/nodes/plex-db/README.md)
   (`ghcr.io/stevezau/plex-marker-agent`), the
   [Windows build](https://github.com/stevezau/media_preview_generator/blob/dev/nodes/windows/README.md) or the
   [macOS build](https://github.com/stevezau/media_preview_generator/blob/dev/nodes/macos/README.md).
2. In the app, open **Settings → Nodes → Add node** and enter its address (for example `http://plex-host.lan:9494`) and key.
   See [Adding a node](#adding-a-node).
3. Open **Servers → your Plex → Edit → Connection → Plex database** and pick the node. The one-time database-write
   confirmation still applies when you turn on Intro & Credits.

The node's card on the Nodes page shows its state. The app needs node version 1.3.0 or newer and says which side to update.
**Not confirmed** on the server's **Connection** tab means the node reports a new id: type its key again on its Settings tab.
While the node isn't answering, markers wait and the next Intro & Credits job sends them. The node also serves
[chapter thumbnails](#plex-chapter-thumbnails), [loudness](plex-loudness-normalization.md),
[voice activity](plex-subtitle-auto-sync.md) and Library Health's database counts.

### Jellyfin: the Media Preview Bridge plugin

Jellyfin has no core API for markers. The **Media Preview Bridge** plugin, the same one used for trickplay, also handles
markers. The Processing tab shows whether it's installed and its version, with an **Install** or **Update** button. Markers
show as Skip Intro, Skip Credits, Skip Recap and (for a preview you added) Skip Preview.

### Emby: the Media Preview Bridge for Emby plugin

Emby has no API for markers, so the **Media Preview Bridge for Emby** plugin stores them as Emby's own intro and credits
chapter markers, next to the file's own chapters, which it never changes. It puts them back when a metadata refresh deletes
them.

The Processing tab shows whether the plugin is installed and its version. **Install** (when Emby's plugin catalog lists it)
installs it and restarts Emby. Otherwise use **Install by hand**:

1. Download the DLL for your Emby version from the plugin's GitHub release (tags `emby-plugin-v…`):
   `MediaPreviewBridge.Emby-4.11.dll`, `MediaPreviewBridge.Emby-4.10.dll` or `MediaPreviewBridge.Emby-4.9.dll`.
2. Rename it to `MediaPreviewBridge.Emby.dll`.
3. Copy it into Emby's `plugins` folder (`/config/plugins` in the official Emby container) and restart Emby.

The API key or user this app uses for Emby needs administrator rights.

- On Emby 4.11.0.14 or newer with the newest plugin, the tab's **Can show** reads **Intro · credits**: a scene after the
  credits stays. **Check servers** adds the credits end to markers sent earlier.
- On older Emby, **Can show** reads **Intro · credits start**, and Skip Credits always skips to the end of the file.
- Emby has no button for recaps or previews.
- **When Emby has its own markers** works like Plex's setting. Emby's own come from its intro detection (Emby Premiere) or
  another plugin.
- Each version of a video is its own Emby item and gets its own file's markers.
- Viewers can skip intros only when the Emby server has an active Emby Premiere key. Without one, Emby shows "Skip Intro" a
  few times and then asks for Premiere. The credits "Up Next" prompt works either way.

### Multi-version Plex items

A Plex item with several versions (a movie in two cuts, an episode with two releases) has one marker set. A marker type shows
only once every version has one and they agree within 2 seconds, so a newly added version hides the item's markers until it
is checked. Jellyfin and Emby versions each get their own.

### Checking the servers still show them

Plex's own detection, or a server rescanning a replaced file, can drop this app's markers. So before a job reports a file
**Up to date**, it reads back what the server shows and writes the markers again if they're gone or different. **Markers
written** means the job changed what the server shows.

When a webhook job publishes to a replaced file, a **Verify: …** job checks it again later (at least 10 minutes), because
servers often rescan. There is none when the retry count under **Settings → Processing options → Retry policy** is 0.

In the Inspector, **On your servers** says what each server shows now. **Check Intro & Credits now** checks a file no job has
looked at.

### Check servers

**Intro & Credits · Check servers** reads back everything this app has published and re-sends what is missing or changed,
unless that server is set to keep its own. It runs daily at 04:30 while Intro & Credits is on for a server, and waits while
processing is paused. Run it now from **Automation → Schedules** (the **Check servers** card, **Run now**) or with
`POST /api/markers/reconcile`. It runs at Low priority, one at a time, up to 500 files per job; the rest follow on a later
one.

A publish that failed is tried again after 1, 2, 4, 8 and 16 days.

### Webhook follow-ups

A webhook creates a separate job for each feature that is on for the file's library: previews, Intro & Credits, Plex loudness
and Plex voice activity. A file no library holds (often a missing path mapping) gets no job; webhook activity shows it as
ignored, and the log says which path mapping it likely needs.

The Intro & Credits job starts after the webhook delay. A webhook pinned to one server (`/api/webhooks/server/<id>`, or
`?server_id=`), an Emby or Jellyfin webhook, or a **Recently added** scan of Emby or Jellyfin publishes to that server only.
Anything else goes to every server with Intro & Credits on.

A file that isn't on disk or in a server's library yet is retried as previews are ([Retries and
attempts](#retries-and-attempts)). The job stays one row, **Pending** with a **Retry 1/5** chip, and **Retry now** starts it
at once. Files from the same sender or season that arrive while the job waits join it.

### Reading an Intro & Credits job's log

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

Each line of a file starts with its title. Times are the container's local time.

- **(asked now)** means this job asked the source. **(saved \<date\>)** means it reused a stored answer.
- "not needed (already decided)", "skipped (daily limit reached)" and the like say why a source wasn't asked.
- **Decided** gives each type and the sources behind it, or why nothing was found.
- Each server gets a line starting with its name: what was added, replaced, kept, waiting or failed.

A file with nothing new writes no lines unless the log level is **DEBUG**.

### Troubleshooting Intro & Credits

**Edit → Processing → Intro & Credits** checks whether a server can receive markers now.

| What you see | What to do |
|---|---|
| "Intro & Credits is off for this server" | Turn on **Send Intro & Credits markers to this server**. |
| Plex: "Confirm the Plex database write to turn this on" | Read the dialog and click **Enable for Plex**. |
| Plex: "Can't reach Plex to confirm Plex Pass, so markers wait until Plex answers" | Plex is probably restarting. Affected files are retried. |
| Plex: red **Not active** next to **Plex Pass** | Add Plex Pass to this Plex server. Plex hides all markers without it. |
| Plex: "Plex's database is on a network share (…)" | Run this app on Plex's machine, or run a [Plex database node](#plex-on-another-machine-the-plex-database-node) next to Plex. If the message says "where the Plex database node runs", fix the node's mount. |
| Plex: "…a filesystem this app doesn't recognise as a local disk (…); Plex stays read-only" | Check the mount, and open an issue if it is local. |
| Plex: "Plex is running, but not with the database file this app sees at …" or "Plex doesn't have its database open through this folder right now…" | Start Plex, and map its config folder into both containers from the identical host path. |
| Plex: "Plex hasn't created its marker tag yet…" | Run Plex's intro or credits analysis on any item, then check again. |
| Plex: "…data has an unknown shape; not writing markers." or "…more than one marker tag row…" | Update this app. If it still happens, open an issue with your Plex version. |
| Plex: "Plex's database was busy (held by another program) for N s…" or "Another task is still using this Plex database…" | The job retries it. If it keeps happening, schedule Kometa or other tools that write to Plex's database outside your Intro & Credits jobs. |
| Plex: "This app (user N) can't write …" or "The Plex database node (user N) can't write …" | Set the app's (or node's) `PUID` and `PGID` to the user that owns Plex's files. |
| Plex: "… the folder is read-only." | Mount Plex's config folder read-write (no `:ro`). |
| Jellyfin or Emby: **Not installed** or **Update needed** | Click **Install** or **Update**. For Emby without a catalog listing, [install by hand](#emby-the-media-preview-bridge-for-emby-plugin). |
| Jellyfin or Emby: "Can't reach …" | Check the server is up and reachable from this app. |
| Jellyfin or Emby: "… rejected this server's credentials; reconnect it" or "… needs administrator rights" | Reconnect the server on the **Servers** page with an administrator account or API key. |
| Emby shows "Unlock Feature" on **Skip Intro**, or the **Emby Premiere** row reads "Viewers can't skip intros…" | Add an Emby Premiere key to the Emby server. The tab notices it within an hour. |
| Settings: **Matching audio across a season** shows **Not available** | Use the amd64 Docker image. The arm64 image and some custom ffmpeg builds lack chromaprint. |
| Settings: **On-screen credit text** shows **Not available** | Use the Docker image. A timed-out check clears itself after 10 minutes. |
| Log: "Credit text detection on \<device\>: CPU (\<reason\>)" on a GPU host | Check the GPU is passed into the container. "This app can't read credits on this type of GPU" needs nothing. The arm64 image always uses the CPU. |
| Log: "Credits on \<device\>: read on the CPU until the app restarts…" or "…the GPU crashed…" | Files are read on the CPU. Check the host's kernel log (`dmesg`). For "GPU HANG" on an Intel Tiger Lake or Alder Lake GPU, add `i915.enable_guc=3` to the host's kernel options and reboot (Unraid: the `append` line of the flash drive's Syslinux config; other Linux: `options i915 enable_guc=3` in `/etc/modprobe.d/i915.conf`, then rebuild the initramfs). Include the "Credit text details for a bug report" line in an issue. |
| Log: "Credits decoding on \<device\> doesn't match the reference decode…" | For a decode error, check the GPU is passed into the container. If frames differ, open an issue with the line. |
| Log: "…earlier fingerprint ffmpegs are still stuck…" or "…earlier ffprobes are still stuck…" | Check the media mount (NFS or SMB) responds. The files are tried again on the next job. |

A file's row (the job's Files panel, the Inspector) can also say:

| Message | What to do |
|---|---|
| **Waiting**: "Emby doesn't show which of this item's versions is this file yet…" | Wait for Emby's scan. If it stays, fix the server's path mappings. |
| **Skipped**: "This server was removed", "This server is turned off on the Servers page", "Intro & Credits is off for this server" or "This library isn't selected for Intro & Credits on this server" | Turn it back on, then run the library or **Re-detect** the file. |
| **Skipped**: "This file is excluded on this server" | Remove that server's exclude path if it's wrong. |
| **Failed**: "This file is Emby item 55, another version of item 53; markers not written" | Check how Emby grouped this item's versions. |
| **Failed**: "Couldn't read this server's saved settings (…)" | Check the config volume and the log. |
| "All N file(s) weren't found on disk" or "File not found on disk" | Check the disk is mounted and the server's path mappings. Markers of a missing file are kept, and follow a file you move. |
| "Couldn't share with TheIntroDB: it refused your key." | Check the key under **Settings → Intro & Credits**, then run a job. Waiting times stay queued. |
| "Couldn't share with TheIntroDB: your TheIntroDB account is locked." | Contact TheIntroDB. A new key won't help. |
| "TheIntroDB's daily lookup limit was reached…" | Run a job after the reset time, or add your own key for a higher limit. |

A job's per-server results show **Decided by**: how many files each source decided
([Decided-by counts](reference.md#decided-by-counts)).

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
