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

The first time you open the web interface, you choose an access token. The setup wizard then connects a server, checks
that the app can open its files and lets you make a first preview.

See [Getting started](getting-started.md#step-3-complete-the-setup-wizard) for each step. Add more servers later on the
**Servers** page.

To test one path in the wizard:

1. On the **Files** step, open **Advanced**.
2. Paste the path under **Check one path**.
3. Choose **Check file**.

It shows the container path and whether the file can be read. To check which library owns it, run a job on that file.

### Open the dashboard

Open `http://YOUR_SERVER_IP:8080` and sign in with your [access token](getting-started.md#authentication-token).

Your version is under the app's name in the top bar. A dot beside it means a newer release is out, or a newer `dev`
build if you use the `:dev` image. Click the version for the release notes.

The **Tools** menu holds the **Inspector**, **Library Health**, **Logs** and **Webhook activity**.

### Dashboard

#### Job priority

Jobs have a priority: **High**, **Normal** or **Low**. Change it from the **Priority** menu in the job's row, while the
job is waiting or running.

Priority decides which file the next free worker takes. A High job goes ahead of a running full scan without cancelling
it. The scan gets no new files until the High job is done, and jobs of the same priority take turns.

#### Jobs that are waiting to start

At most 3 jobs can be loading settings and listing files at once. The others show **Waiting to start** and go in order of
priority, then age.

A job that no open worker group can run doesn't hold up other jobs. A schedule that comes due while its last job is
unfinished doesn't start a second one.

#### GitHub star card

Once this app has made 1,000 new previews, the Dashboard asks for a GitHub star. **Dismiss**, **Star on GitHub** and
**Star** in the top bar each hide the card for good.

### Choosing media for a library scan

In **Start new job**, select your libraries and open **Filter media**:

| Filter | Choices |
|---|---|
| **Added to library** | Any time, the last X days, or a date range. |
| **TV shows** | All seasons, or the latest seasons of each show. |
| **Movies** | All release years, or a year range. |

- **Added to library** is the date your server added the item, in the app's timezone. A date range includes both days.
- For TV, the limit starts at 1 season and counts the highest-numbered seasons you have. Specials are left out.
- For movies, you can leave one end of the year range blank.

A file must match every filter that applies to it. Say season 10 is the latest, but only season 9 was added in the last
7 days: "latest 1 season" with "last 7 days" selects neither.

**Processing order** (newest added, oldest added or random) sorts each library for previews, Plex loudness and Plex voice
activity. Intro & Credits always checks a season's episodes together.

The filters work for every job type and for **Whole library** schedules. A "last 30 days" filter moves forward with each
scheduled job, and a date range stays fixed. Webhooks, **Recently added** schedules and **Process a file or folder**
don't use them.

### Letting new imports jump the queue

**Settings → Processing options → Job execution → Incoming job priority** sets the priority of jobs from webhooks and
**Recently added** scans. The default is **High**, so a new episode is processed while a full scan runs. **Normal** takes
jobs in the order they arrive.

These are the priorities jobs start with:

| Job | Priority |
|---|---|
| **Previews** job you start yourself | **Normal** |
| **Intro & Credits**, **Plex loudness** or **Plex voice activity** job you start yourself | **Low** |

A schedule's **Priority** starts on **Default**, which means:

| Schedule job | **Default** priority |
|---|---|
| Previews in a **Recently added** schedule | Your **Incoming job priority** |
| Previews in a **Whole library** schedule | **Normal** |
| Other job types | **Low** |

### Process a file or folder

**Process a file or folder** runs jobs on media you pick.

1. Tick the job types: **Previews**, **Intro & Credits**, **Plex loudness** or **Plex voice activity**.
2. Search for a show, movie or episode, or browse to a folder or video file. You can also paste container paths, one per
   line.
3. Start the job.

The server box differs by job type:

- For previews, **Publish to** limits both the search and the servers that get the previews.
- For other job types, **Search on** limits the search only. Every enabled server that has the file is processed.

Plex loudness and Plex voice activity need a Plex server and a CPU worker group. They have no option to redo finished
work.

### The jobs list

**Jobs** opens on **Unfinished**: pending and running jobs, including paused ones and retries.

- The search box finds jobs by title or ID.
- **Filters** narrows the list by server, library, job type and status.
- The trash menu clears finished jobs.
- Tick jobs to cancel or delete several at once. Cancelling a job that is waiting to retry cancels its retries.
- Click a count on the **Job statistics** card to show those jobs.

**View logs** opens **Job details**. It has the log and a **Files** tab showing what happened to each file.

### Pause and resume

| Control | What it does |
|---|---|
| **Pause** in the **Workers** header | Stops all processing, including files already running. |
| **Resume** in the **Workers** header | Clears the pause you set there. |
| **Pause** / **Resume** on a job row | Pauses that job only. |
| **Pause** / **Resume** on a node's card | Stops new files going to that node. See [Pausing a node](#pausing-a-node). |

**Pause** in the Workers header stops new manual, scheduled and webhook jobs from starting. Running files stop where they
are and carry on when you resume. The pause survives restarts.

A job you pause on its own finishes its running files and starts no new ones. A schedule's stop time or the Workers
**Pause** still stops those files where they are.

Your pauses and schedule pauses are separate:

- Resuming by hand doesn't clear a schedule's stop time or a [pause schedule](#pause-schedule) window.
- A schedule starting doesn't clear a pause you set.
- **Resume** in the Workers header doesn't resume a job you paused on its own.

### Two jobs on the same file

Only one job of a type (previews, Intro & Credits, loudness or voice activity) works on a file at a time. In a second job
of that type, the file waits and the workers take other files. When only waiting files are left, the job shows, for
example, **1 file waiting for another job**. It then checks the file again and does only what is left, unless you chose
**Regenerate all** (previews) or **Check files again** (Intro & Credits).

If a schedule's stop time, a [Pause schedule](#pause-schedule) window or the Workers **Pause** stops the first job part
way through the file, the second job waits until the first resumes. While it waits, the **Whole library** schedule that
started it doesn't start another job of that type.

### Schedules

Go to **Automation → Schedules** and choose **Add schedule**.

| Setting | What to pick |
|---|---|
| **Job type** | One or more. Each type creates its own job. |
| **Libraries** | All, or specific ones. |
| **Files** | **Whole library** or **Recently added**. |
| **When** | **Specific time**, **Interval** or **Cron expression**. |
| **Stop time** | Optional. Pauses the schedule's running jobs at that time of day. |
| **Priority** | See [the defaults](#letting-new-imports-jump-the-queue). |

**Stop time** isn't offered with **Interval**. **Whole library** also has **Processing order** and the
[media filters](#choosing-media-for-a-library-scan).

With [Recently added](#option-b--recently-added-scanner-universal), previews are made only if **Previews** is ticked. The
other ticked job types run on the files it finds.

#### Built-in jobs

The app runs two daily jobs. You can change their time or switch them off, but not delete them.

#### Library Health check job

It runs at 03:00 and counts what each library still needs.

It then starts a low-priority catch-up job for each Plex library missing 500 files or fewer of previews or chapter
thumbnails. Bigger gaps are left to your own schedules. You can turn the catch-up jobs off and keep the check.

#### Check servers job

It runs at 04:30 and puts back markers a server lost. It does nothing while Intro & Credits is off for every server, and
waits while processing is paused.

**Run now** works even when the job is switched off. See [Check servers](#check-servers).

### Logs and webhook activity

**Tools → Logs** follows the app's log. **Copy** and **Download** take only the lines already loaded and shown.

**Tools → Webhook activity** lists the last 100 incoming webhooks, kept across restarts. If the list is empty, try
**Reset filters**.

### Settings

A server's connection, libraries and path mappings are on the **Servers** page. **Servers → Edit → Setup Health** checks a
server's settings. See the [Setup Health guide](guides/previews-readiness.md).

Most settings, and **Triggers** on the Automation page, save as you edit. Two don't:

- Worker groups need **Apply group changes**.
- The pause schedule has its own **Save**.

### Worker groups and availability

**Settings → Workers** (or **Manage groups** on the Dashboard) says which jobs use your hardware, and when. A worker
handles one file at a time.

A group has a name, an availability (**Always available** or **Weekly hours**) and one or more devices. A device is a CPU
or GPU, on this app or on a [node](#remote-nodes).

Each device has its own **Workers** count (1 to 64) and the **Jobs** it may run. Start with one group and add more when
devices need different hours.

| Device | Can run |
|---|---|
| CPU | Every job type. |
| GPU | Previews (including chapter thumbnails) and Intro & Credits. |

Loudness and voice activity wait until you add a CPU device. Set FFmpeg threads per GPU worker under **Processing options
→ GPU device tuning**.

#### Example: an off-hours group

Make a group called **Off-hours**, open daily from 01:00 to 07:00. Give it 3 NVIDIA workers for previews and Intro &
Credits, and 10 CPU workers for loudness.

To analyse loudness one file at a time, give a CPU device 1 worker and allow only loudness.

#### Change worker counts

The **−** / **+** buttons in the Dashboard's **Workers** panel change a device's count at once, down to 1. To use zero
workers, remove the device or disable the group. Neither stops a file that is already running.

Groups open at the same time add their counts together, even for the same device. The most you can have open at once is
64 CPU and 64 GPU workers for this app, and the same for each node.

A waiting job's row says why it is waiting.

#### What stops work, and when

| Control | Where | What it stops |
|---|---|---|
| Job schedule stop time | **Automation → Schedules** | That schedule's jobs, including running files. |
| Worker availability | **Settings → Workers** | New files only. Running files finish. |
| Pause schedule | **Settings → Pause schedule** | All processing, including running files. |

Times are in the app's timezone. The days you pick are the days a window starts: Monday 23:00 to 07:00 ends on Tuesday
morning.

### Routing rules

These rules send files that a CPU handles badly to a GPU. They matter when both GPU and CPU workers make previews.

Set them under **Settings → Processing options → Routing rules**. Changes apply to preview jobs started afterwards.

| Rule | Default | What happens to a matching file |
|---|---|---|
| **Dolby Vision Profile 5 needs a GPU** | On | It waits for a GPU worker, even a busy one. |
| **HDR prefers a GPU** | Off | It waits for a GPU worker while your CPU workers have other files. |

A CPU is much slower on Dolby Vision Profile 5 and usually gets the colours wrong. With **HDR prefers a GPU** on, an idle
CPU worker still takes an HDR file.

A CPU worker also takes the file when no GPU worker can: the GPU group is off or outside its hours, or the only GPU is on
a node that can't see the file.

### Pause schedule

This pauses all processing, including running files, at set times each week.

1. Go to **Settings → Pause schedule**.
2. Turn on **Enable pause schedule**.
3. Choose **Add window** and set its days and times.
4. Choose **Save**.

Scheduled jobs that come due during a window are skipped and not caught up. Webhook and manual jobs are still created and
wait. A **Pause** you set yourself stays until you choose **Resume**, even after a window ends.

### Retries and attempts

A file is retried when the media server hasn't indexed it yet, or when the failure may clear. Set this under **Settings →
Processing options → Retry policy**.

| Setting | Range | Default |
|---|---|---|
| **Retry count** | 0 to 10. 0 turns retries off. | 5 |
| **Initial retry delay** | 10 to 300 seconds. | 30 |

At 30 seconds, the waits are 1 min, 2 min, 5 min, 15 min, then 1 h each. Other values scale them, and anything under 15
acts as 15.

A count of 5 allows up to 6 attempts. A job and its retries are one row:

- **Retry now** skips the wait.
- **Job details** has the log of each attempt.

When the retries run out, the job lists the files still missing. The next scheduled scan picks them up.

### Plex chapter thumbnails

These are optional images for the chapters Plex already knows about. They need Plex Media Server **1.43.4 or newer**. The
app never changes the video or Plex's chapter times.

1. Go to **Servers → your Plex → Edit → Processing → Chapter thumbnails**, turn on **Generate chapter thumbnails** and
   save. It is off by default, and lets the app write chapter images and record them in Plex's database.
2. Open **Setup Health**. The app needs Plex's database on the same machine, or a
   [Plex database node](#plex-on-another-machine-the-plex-database-node) beside Plex, picked under **Edit → Connection →
   Plex database**.
3. In Plex, set **Settings → Library → Generate chapter thumbnails** to **Never**, so Plex doesn't replace these images.
   This covers all Plex libraries, and the app checks it but doesn't change it.
4. Run your usual **Previews** job.

Intro & Credits can stay off. Schedules and webhooks include chapters while the setting is on.

A normal job fills in missing or out-of-date chapter images. It leaves titles whose images Plex made itself, and
**Regenerate** rebuilds those too.

#### Files that get no chapter thumbnails

- Dolby Vision Profile 5, and other Dolby Vision with neither an HDR base layer nor an SDR picture.
- A version split into several files.
- A chapter that starts after the video ends.

With several versions of a title, the images come from one version, as in Plex.

#### Check chapter results

Chapter images are made on the CPU, even by a GPU worker, with up to five minutes for each one. The job's **Files** tab
reports previews and chapters separately, with a reason:

| Result | Meaning |
|---|---|
| **Ready** | The images are done. |
| **Waiting for Plex** | Plex hasn't indexed the file or analysed its chapters yet. |
| **Failed** | See the reason shown. |
| **No chapters** | The file has none. |

**Review chapter warnings** on the Dashboard opens past jobs that ended with chapter problems. **Re-run job** starts one
again.

If FFmpeg can't get an image from a damaged or stalling video, the app uses a frame from its own preview, scaled up. That
image looks softer.

Plex can keep showing an old chapter image after it is replaced, even after you reload Plex Web. Plex can also drop the
images when it re-checks a file, and the next Previews job restores them.

Turning the setting off keeps the images already written. For other problems, see the
[chapter Setup Health checks](guides/previews-readiness.md#chapter-thumbnails).

### Automatic GPU to CPU fallback<a id="automatic-gpu--cpu-fallback"></a>

| What goes wrong on the GPU | Where the file goes |
|---|---|
| Unsupported codec, hardware error or crash | Another of your GPUs, then the CPU. |
| Stall, or a disk read failure | The same worker retries it on the CPU. |

The job log gives the reason, and the worker card shows **On CPU**.

When one GPU falls back on 5 files in a row, the bell shows **GPU keeps failing: files are running on the CPU** with the
last reason. It clears once that GPU finishes a file.

If much of your library never decodes on the GPU, add a CPU worker group under **Settings → Workers**. Those files can
then go straight to CPU workers.

#### Slow scans on big libraries

A full scan first checks every file for an existing preview. **Settings → Processing options → Library scanning → Files
checked at once** sets how many are checked in parallel.

- Leave it on **Auto** to start with.
- Raise it if checking is slow on fast storage.
- Lower it if a single spinning disk struggles.

It doesn't change the number of FFmpeg processes.

### Automation page

| What you want | Where |
|---|---|
| Webhook settings and URLs to copy | **Automation → Triggers**. See [Webhook integration](#webhook-integration). |
| Schedules | **Automation → Schedules**. See [Schedules](#schedules). |
| Plex webhook and Recently added scan | **Servers → Edit → Webhook & Scanner**. See [Auto-trigger from Plex](#auto-trigger-from-plex-no-sonarrradarr). |

Under **Triggers**, **Publish to which server?** limits a URL to one server.

### Inspector

**Tools → Inspector** shows one movie or episode: its thumbnails, intro and credits on each server, and Plex's loudness
and voice activity.

Search by name, or type a path starting with `/`. You can bookmark `/inspector?path=<file>`, and the eye button on a
job's file rows opens it. Click a thumbnail to see it large: **←** and **→** step through, **Esc** closes.

Looking changes nothing.

| To do this | Use |
|---|---|
| Rebuild the preview on every server that has the file | **Regenerate preview** |
| Ask every intro and credits source again | **Re-detect Intro & Credits** |
| Analyse loudness or voice activity | **Start new job** (see [Plex voice activity](plex-subtitle-auto-sync.md)) |

#### Adjust intro and credits by hand

**Adjust** moves the intro and credits one second at a time on frames from the video. It works for a file the app has
already checked, and saving sends the times to your servers and keeps them.

The frames are read on the CPU, and nothing is written next to your media. Dolby Vision Profile 5 colours look wrong
there.

#### Reset a file in the Inspector

**Reset**, next to **Adjust**, asks before it does anything. It offers only the actions that apply to the file.

| Action | What it does |
|---|---|
| **Use this app's markers for this file** | Replaces the markers on every server, even ones set to be kept. |
| **Keep the server's markers for this file** | Goes back to each server's setting. |
| **Remove (server name)'s markers** | Deletes the markers a Plex server made itself. |
| **Clear what this app found** | Forgets everything found for the file and reads it again. |
| **Delete preview** | Removes this app's preview from every server. |

Neither of the first two removes markers this app already wrote. Those stay until the server detects its own again or a
job replaces them.

**Remove (server name)'s markers** deletes from Plex's database, then reads the file again. Markers this app sent stay,
and Plex may detect its own again when it next analyses the file. It needs Plex database writes confirmed on **Servers**,
and a [Plex database node](remote-nodes.md) when Plex runs on another machine.

**Clear what this app found** also forgets markers you locked or adjusted. Servers keep their markers until the new job
finishes.

**Delete preview** leaves a preview the server made itself. Nothing is made again until the next job.

### Library Health

**Tools → Library Health** shows how many files in each library still need each job type and chapter thumbnails.

Click a number to list those files and start a job for them. Past 1,000 files, the job covers the whole library.

Checking only reads. **Check again** runs it, and so does the [nightly check](#built-in-jobs).

#### What the Library Health numbers mean

- For Intro and Credits, the number is files that haven't been checked yet. Many shows have no intro, and those are in
  the striped part of the bar.
- A preview counts when its file exists, or on Jellyfin when Jellyfin says it has one.
- A file a job found broken counts as **can't be read** until the file changes.
- **N in new folders** counts files in a server folder that this app hasn't loaded, so jobs skip them. To include them,
  click **Refresh libraries** on the server's card on **Servers**. To leave them out, add the folder under
  **Servers → Edit → Exclude paths**. Then click **Check again**.

On Emby and Jellyfin, this page doesn't check that a preview was made from the current video. A preview job does, for
previews this app made.

Without Plex's database (opened directly or through a
[Plex database node](#plex-on-another-machine-the-plex-database-node)), only previews are counted for Plex. Jellyfin
Intro and Credits and Emby previews take longer to count, and show the last numbers until the check finishes.

#### Results from an earlier version

**N from an earlier version** under Intro or Credits counts results made before an app update that can change them.
**Redo** reads both intros and credits again for those files in that library. The count can include files the update
doesn't change. **Redo** keeps their results.

The number changes at the next check, not when the redo ends. The nightly check never redoes them. Files where the server
keeps its own marker aren't counted.

#### Previews Plex isn't showing

Two notices can appear on this page and in the bell.

**N previews are made but Plex isn't showing them.** **Review & fix** asks Plex to re-read those videos, one at a time,
so thousands take hours. A re-read clears chapter thumbnails, and if you have them on, a preview job adds them back.

**New previews only show in Plex after its maintenance window (…).** To see them sooner, set the Plex jobs it lists to
"As a scheduled task and when media is added". **Setup Health** offers the change, and Plex jobs that this app does itself
are best set to **Never**.

### Reverse proxy

The app serves HTTP on port `8080`. Its [live updates](reference.md#live-update-events) are ordinary HTTP requests, so your
reverse proxy needs no WebSocket settings.

A proxy with its own sign-in can [sign users in](reference.md#reverse-proxy-sign-in-auth_methodproxy) to this app too.

If your proxy has its own sign-in, let `/api/webhooks/` and `/api/node-link/` through without it, or give Radarr, Sonarr
and [worker nodes](remote-nodes.md) the app's direct address. Both paths check their own secret or key.

#### Nginx

```nginx
location / {
    proxy_pass http://localhost:8080;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
}
```

#### Apache

Enable the required modules first:

```bash
sudo a2enmod ssl proxy proxy_http headers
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

    ProxyPass / http://127.0.0.1:8080/
    ProxyPassReverse / http://127.0.0.1:8080/

    ProxyRequests Off
    ProxyPreserveHost On

    Header edit Location ^http://(.*)$ https://$1
</VirtualHost>
```

#### Traefik

A standard HTTP router and service is enough.

### Authentication

You sign in to the web interface with an access token. You choose it the first time you open the app, and it is saved in
`/config/auth.json`. The `WEB_AUTH_TOKEN` environment variable overrides it.

**Sign out** signs out this browser only. Changing the access token signs out every browser, except one that changed it by
restoring a full backup. If a button says the page's security token is out of date, reload the page.

#### Call the API from a script

Send the access token in a header on every request. A cookie from `POST /api/auth/login` doesn't work for changes.

With a Bearer token:

```bash
curl -H "Authorization: Bearer YOUR_TOKEN" http://localhost:8080/api/jobs
```

With the `X-Auth-Token` header:

```bash
curl -H "X-Auth-Token: YOUR_TOKEN" http://localhost:8080/api/jobs
```

Wrong access tokens and webhook secrets are rate limited, as are some API calls. See
[Authentication](reference.md#authentication) and [Rate limiting](reference.md#rate-limiting).

---

## Nodes<a id="remote-nodes"></a>

A node is another machine that runs part of the app's work. A **worker node** lends its GPU or CPU. A **Plex database
node** runs beside Plex to open its database.

[Use another machine's GPU](remote-nodes.md) says which you need and how to set it up.

### Running a worker node

Follow [Set up a worker node](remote-nodes.md#set-up-a-worker-node). This section is for when you want to change the
command from **Add node**.

#### What the worker node command does

It mounts your **Media folder** at `/media`, read-only. **Add node** then looks for each library's folder there and fills
in the mappings. Correct any it couldn't find.

It passes your GPU to the container:

| Runs on | What the command adds |
|---|---|
| Docker, NVIDIA | `--gpus all -e NVIDIA_DRIVER_CAPABILITIES=all` |
| Docker, Intel or AMD | `--device /dev/dri:/dev/dri` |

- Dolby Vision tone mapping on NVIDIA needs `NVIDIA_DRIVER_CAPABILITIES=all`.
- Without `/dev/dri` on the machine, the Intel or AMD container doesn't start ("error gathering device information").

For Docker Compose, use the file in
[`nodes/worker/`](https://github.com/stevezau/media_preview_generator/blob/dev/nodes/worker/docker-compose.yml). Set
`APP_URL` to the app's address and `NODE_CODE` to the code in the command.

#### Worker nodes over http and https

Over plain `http`, the node's key is sent unencrypted. Another machine that answers at the app's address can also send
the node work, so give the app a fixed address or use `https`.

If the app's `https` certificate is self-signed or from your own certificate authority:

- On Docker, mount a file that has the certificate into the node's container. Set `REQUESTS_CA_BUNDLE` to the file's path
  there.
- On a Mac, use the app's `http` address.

About 20 worker nodes can call one app at once. With more, the app's pages get slow.

### Media folders and node states

On the node's **Media** tab, each row pairs a folder this app uses with the folder where the node sees the same files.

- **Test access** checks up to 3 real files per library folder for the same size and modified time (within 2 seconds).
- The node takes no files from a library with no mapping row.
- If a library's files are links into another folder, add a row for that folder too.

#### Node states

A node's card shows its state. A **Ready** node gets work, and so does one showing **GPU lost**. The node's **Setup
Health** tab says what is wrong.

| State | What it means |
|---|---|
| **Connecting…** | The app is checking the node. |
| **Offline** | The node doesn't answer. |
| **Key refused** | The app and the node have different keys. |
| **Update needed** | The node and the app need to be on the same version. |
| **FFmpeg missing** | FFmpeg doesn't run on the node. |
| **Temp folder problem** | The node can't use its temp folder. |
| **Access problem** | The node can't see your media files. |
| **GPU lost** | A GPU stopped working. Only that GPU's workers stop. |
| **Added twice** | One machine is added at two addresses. |
| **Paused** | You paused it. |

A node shows **Access problem** when it can't see 3 different files within 10 minutes. It gets no new work until **Test
access** passes. The app also checks again every 5 minutes.

If a node goes away in the middle of a file, another worker takes the file.

### Pausing a node

Click **Pause** on the node's card. It finishes the files it has and takes no more. **Resume** gives it work again.

Pausing a Plex database node stops this app reading and writing Plex's database through it, at once. Jobs that need the
database try their files again a few times. Files still left wait for the next job that covers them.

#### What a node's card shows

A worker node's card, and **This app**, has a column for each GPU and one for the CPU. While files run there, each worker
has a line with its file and how far it is, or **Free**.

The icon on a line is the job type, in the same colour as on the Dashboard. **on CPU** marks a file the GPU couldn't do.

### The menu bar icon on a Mac<a id="menu-bar-icon"></a>

The macOS installers add **Media Preview Node** to the menu bar, one icon for both kinds of node. The app is in your home
folder's `Applications`. To leave it out, add `--no-icon` to the install command.

| Icon inside the frame | Meaning |
|---|---|
| Triangle | Waiting |
| Triangle with a dot | Working |
| Two bars | Paused |
| Exclamation mark | Trouble |

Click it to read what the node is doing.

- **Show log** opens the node's log.
- **Restart** starts the node again.
- **Quit** stops the icon and every node on this Mac until you next log in, or until you open **Media Preview Node**.
- **Open the app**, **Pause** and **Resume** are there for a worker node that connects to the app. Pause and Resume work
  like the [buttons on its card](#pausing-a-node).

### Moving a node to connect to the app

A worker node you added by address can call the app instead. It keeps its name, mappings and worker groups.

1. Open the node's **Settings** tab.
2. Click **Let the node connect to this app**.
3. On Docker, add the `APP_URL` and `NODE_CODE` it shows to the container's environment variables, then recreate the
   container. On a Mac, run the installer command it shows.

For a node that already calls the app, **Reconnect this node** on the same tab makes a new command. Use it for a node
that lost its settings or moved to another machine.

### When the app's address changes

A node added by address needs nothing. A node that calls the app needs the new address, but no new code.

#### Give a Docker node the app's new address

Set `APP_URL` to the new address and recreate the container.

#### Give a Mac node the app's new address

In `~/mpg-node`, where the app's command put the installer, run this. `X.Y.Z` is the app's version.

```bash
./install-worker.sh --version X.Y.Z --app http://NEW_ADDRESS:8080
```

Add `--no-icon` if you installed with it.

### When a node's address changes

A node that calls the app needs nothing. For a node added by address:

1. Click **Edit** on its card.
2. Change **Address**.
3. Click **Save**.

### Updating a node

A worker node must run the same version as the app. After you update the app, a worker node that is behind shows
**Update needed** and gets no work until you update it.

Click **Update** on the node's card. The window shows what to do for that node, and says when it is up to date. The
node keeps its name, folders and worker groups.

#### Update a worker node on Docker

Choose how you installed it: **Compose**, **docker run** or **Unraid**. Then follow the steps the window shows, with the
same settings and `/config`. The one-time code is used only the first time, so you can leave it in.

Watchtower can update the node if it and the app use a tag that moves, such as `latest`.

#### Update a worker node on a Mac

Click **Update now**. The node finishes the files it is working on, installs the app's version from GitHub and comes
back. If files are still running after 30 minutes, the update stops. Click **Try again** when they finish.

When the window has no **Update now**, paste the command it shows into Terminal on that Mac. A node added by address
always needs the command. A node that calls the app needs it once, and updates from the window after that.

Add `--no-icon` to the end of the command if you installed the node with it.

#### Update a Plex database node

Its version doesn't have to match the app's. Its card shows **Update needed** when it is too old.

On Docker, choose how you installed it and follow the steps the window shows. Keep the node's `/config`, which holds the
loudness undo record. On Windows or a Mac, run the command the window shows on that machine.

### Removing a node

1. If a Plex server uses the node, choose something else under **Plex database** on that server's **Connection** tab.
2. Click **Remove** (the bin) on the node's card. The node leaves its worker groups, and a group with no other device is
   removed too.
3. The node keeps running, so stop it on its own machine.

A Plex database node's `/config` holds the undo record of its loudness writes (`loudness-writes.jsonl`). Keep it, or
[undo](plex-loudness-normalization.md#undoing-it) those writes first.

#### Stop a removed node

| Node | How to stop it |
|---|---|
| Docker Compose | `docker compose down` |
| Worker node, `docker run` | `docker rm -f media-preview-node` |
| Plex database node, `docker run` | `docker rm -f plex-marker-agent` |
| Worker node on a Mac | Run its [`uninstall-worker.sh`](https://github.com/stevezau/media_preview_generator/blob/dev/nodes/macos/README-worker.md#uninstall). |
| Plex database node on Windows | Run its [`uninstall.ps1`](https://github.com/stevezau/media_preview_generator/blob/dev/nodes/windows/README.md#uninstall). |
| Plex database node on a Mac | Run its [`uninstall.sh`](https://github.com/stevezau/media_preview_generator/blob/dev/nodes/macos/README.md#uninstall). |

The Windows and macOS uninstallers for the Plex database node keep the undo record. It is in one of these folders:

- Windows: `%LOCALAPPDATA%\MediaPreviewGenerator\node`
- macOS: `~/Library/Application Support/MediaPreviewGenerator/node`

### Plex on another machine

[Set up a Plex database node](remote-nodes.md#set-up-a-plex-database-node) beside Plex. Plex installed on Windows or
macOS needs one even when the app runs in Docker Desktop on the same computer.

### One node with both roles

On the machine that runs Plex, one container can be both the worker node and the Plex database node. Start the app's
image, with the same tag as the app:

```bash
docker run -d --name media-preview-node --restart unless-stopped -p 9494:9494 \
  -e MODE=node -e NODE_NAME=plex-box -e NODE_ROLES=worker,plex_db \
  -e PUID=1000 -e PGID=1000 \
  -e PLEX_CONFIG_DIR="/plex/Library/Application Support/Plex Media Server" \
  --device /dev/dri:/dev/dri \
  -v /path/to/media:/media:ro \
  -v /path/to/plex/config:/plex \
  -v /path/to/node/config:/config \
  stevezzau/media_preview_generator:X.Y.Z
```

Before you run it:

- `--device /dev/dri:/dev/dri` is for an Intel or AMD GPU. For NVIDIA, replace it with
  `--gpus all -e NVIDIA_DRIVER_CAPABILITIES=all`, and with no GPU, leave it out.
- Set `PUID` and `PGID` to the user Plex runs as. The node writes Plex's database as that user.
- Don't mount Plex's config folder read-only.
- `X.Y.Z` is the app's version.

Then [add it by its address](remote-nodes.md#add-a-node-by-address), pick your Plex under **Use it for**, and add it to a
worker group.

### A node behind a reverse proxy

This is for a node added by address. Send only this app's traffic to the node through the proxy.

Over plain `http` the app sends the node's key unencrypted. Use `https` to keep it private.

The node counts every request as coming from the proxy. After too many wrong keys it holds back everyone behind the proxy
for a while. The app still gets in when the node's key has 32 characters or more. The node also limits the connections open
from one address.

#### A node proxy with your own https certificate

This applies when the certificate is self-signed or from your own certificate authority.

1. Make a file with the usual public authorities plus your certificate at the end. You can start from your host's
   `/etc/ssl/certs/ca-certificates.crt`.
2. Put the file in the app's container.
3. Set `REQUESTS_CA_BUNDLE` to its path.

The file replaces the app's list for every `https` connection, including Plex, Emby and Jellyfin. Keep the public
authorities in it.

---

## Webhook integration

Radarr, Sonarr, Tdarr or your own script can tell the app about a new or changed file. The app waits, so your media
server can add the file, then processes only that file. You need at least one server on the **Servers** page.

| Who sends the webhook | Servers that get the result |
|---|---|
| Radarr, Sonarr or a script | Every server that has the file |
| A media server | That server only ([exception for Plex](multi-server.md#webhook-configuration-per-vendor)) |

### Webhook secret

A webhook signs in with your access token, or with a separate webhook secret. To make a secret:

1. Open **Automation → Triggers**.
2. Next to **Webhook secret**, click **Generate**, or type your own and click **Save secret**.

The secret can't be the same as your access token. Wherever these steps say token, you can use the secret.

Send it in one of these ways:

| Method | What to enter |
|---|---|
| Radarr and Sonarr login fields | Leave **Username** empty and put it in **Password** |
| Header | `X-Auth-Token` as the key, the token or secret as the value |
| Bearer token | `Authorization: Bearer YOUR_TOKEN` |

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

To give one URL its own delay, add `?delay=<seconds>` to it, from 1 to 3600. It overrides **Delay before processing**.
If the URL already has a `?`, use `&delay=`.

```text
http://your-server:8080/api/webhooks/radarr?delay=30
http://your-server:8080/api/webhooks/sonarr?delay=300
http://your-server:8080/api/webhooks/incoming?token=YOUR_TOKEN&delay=30
```

Use the same delay on every URL one app sends to, because the latest request sets the timer.

### Custom webhook (Tdarr, scripts, etc.)

Use this when a tool such as Tdarr changes a file after Sonarr or Radarr imported it. Sonarr and Radarr send nothing
then.

Send a `POST` to `/api/webhooks/custom` with `file_path` (one file) or `file_paths` (several), and your
[token or secret](#webhook-secret):

```json
{
  "file_paths": [
    "/media/tv/Show/Season 01/S01E01.mkv",
    "/media/tv/Show/Season 01/S01E02.mkv"
  ],
  "title": "Optional display label"
}
```

`title` is the name shown in the jobs list. To check the connection without processing anything, send
`{"eventType": "Test"}`. Every field is in the [reference](reference.md#post-apiwebhookscustom).

#### Configure Tdarr

Tdarr uses its **Send Web Request** Flow plugin.

1. In the app, open **Automation → Triggers** and copy the **Custom Webhook URL**.
2. In Tdarr, open your **Flow** and add **Send Web Request** after the transcode step.
3. Set **Method** to `POST`.
4. Set **Request URL** to the Custom Webhook URL.
5. Set **Request Headers** to:

   ```json
   {"Content-Type": "application/json", "X-Auth-Token": "YOUR_TOKEN"}
   ```

6. Set **Request Body** to:

   ```json
   {"file_path": "{{{args.inputFileObj._id}}}"}
   ```

7. Save the Flow.

> [!TIP]
> Add a **Reset Flow Error** plugin after it. A failed request (if the app is down, say) then doesn't mark the
> transcode as failed.

#### Configure FileFlows

1. In FileFlows, install the **Web** plugin to get the **Web Request** node.
2. Near the end of your **Flow**, add a **Set Variable** node to build the final path.
3. Set **Variable** to `output_file` and **Value** to:

   ```text
   {folder.Orig.FullName}/{file.NameNoExtension}{ext}
   ```

4. After it, add a **Web Request** node.
5. Set **Method** to `POST` and **Content Type** to `JSON`.
6. Set **URL** to the Custom Webhook URL from **Automation → Triggers**.
7. Under **Headers**, add the key `X-Auth-Token` with the value `YOUR_TOKEN`.
8. Set **Body** to:

   ```json
   {"file_path": "{output_file}"}
   ```

9. Save the flow.

#### curl example

```bash
curl -X POST "http://your-server:8080/api/webhooks/custom" \
  -H "Content-Type: application/json" \
  -H "X-Auth-Token: YOUR_TOKEN" \
  -d '{"file_path": "/media/movies/Movie (2024)/Movie.mkv"}'
```

### Webhook settings

On **Automation → Triggers**:

| Setting | Default | What it does |
|---------|---------|-------------|
| **Enable webhook processing** | On | Turns webhooks on or off. |
| **Delay before processing** | 60 s | Wait before a webhook job starts (10 to 300 s). |
| **Webhook secret** | empty | See [Webhook secret](#webhook-secret). |

A file gets previews only if **Previews** is on for its library (**Servers → Edit → Libraries**).

### Batching and the delay

On the Radarr, Sonarr, Sportarr and custom URLs, files that arrive close together become one job, so a season pack is
one job. Each sending app and server selection has its own job.

- Each new file restarts the delay.
- The job starts no later than 10 minutes after its first file, or after the longest delay in it if that is longer.
  Later files start a new job.
- **Start now** on the job skips the wait.

The `/incoming` and `/server/<server_id>` URLs don't group files this way (see
[Webhook delay parameter](reference.md#webhook-delay-parameter)).

If your server hasn't added the file yet, the app [retries](#retries-and-attempts) the work that needs it. Files with a
current preview are skipped.

---

## Auto-trigger from Plex (no Sonarr/Radarr)

For files that Sonarr, Radarr or Tdarr don't send, use the Plex webhook or the Recently added scan. Both are under
**Servers → your Plex → Edit → Webhook & Scanner**.

> [!IMPORTANT]
> Both see new library items only. When Sonarr or Radarr upgrades a file, Plex keeps the same item, so use their
> webhooks (On Upgrade) for upgrades.

### Plex webhook

Before you start, you need:

- An active Plex Pass on the server owner's account.
- **Enable mobile push notifications** turned on in Plex Web → Settings → General. Plex doesn't send new-item events
  without it.

To set it up:

1. Open **Servers → your Plex → Edit → Webhook & Scanner**.
2. Check the URL. It starts as the address you're using now, so change it if Plex can't reach that address.
3. Click **Register with Plex**.

You can check the entry in Plex Web → Settings → Webhooks, and **Remove from Plex** takes it out. A job from this
webhook covers that Plex server only, so set up webhooks for your other servers separately.

The registered URL contains your webhook secret (`?token=…`), never your access token. If you have no secret, one is
made. Saving a new secret updates the URL.

Click **Re-register with Plex** if the app's address changes, or if the log says an update failed.

### Recently added scan<a id="option-b--recently-added-scanner-universal"></a>

A schedule that looks for items added recently. It needs no Plex Pass or push notifications.

1. Open **Automation → Schedules** and click **Add schedule**.
2. Type a **Name**, then pick a server and libraries (or leave all).
3. Under **Files**, choose **Recently added**.
4. Choose a **Look back** window, from 15 minutes to 7 days (default 1 hour).
5. Under **When**, pick how often it runs.
6. Click **Create schedule**.

Make the window a few times your interval, so a short outage doesn't miss items. Items that already have previews are
skipped.

You can have several schedules, for example Movies every 15 minutes and 4K every 6 hours. The **Webhook & Scanner** tab
has **Edit schedules** and **Scan all now**.

### Which option to pick

| | Plex webhook | Recently added scan |
|---|---|---|
| Delay | Instant | Up to your scan interval |
| Needs | Plex Pass and mobile push notifications | Nothing extra |
| Network | Plex must reach this app | This app must reach Plex |

You can turn on both. The scan then catches events Plex drops.

---

## Intro & Credits

Intro & Credits makes Skip Intro and Skip Credits markers for Plex, Jellyfin and Emby. Each file is checked once, and the
markers go to every server that has it. When the evidence doesn't support an intro or credits, nothing is written for it.

[Skip intro and credits](skip-intro-credits.md) explains the feature. The [reference](reference.md#intro--credits) has
every setting.

### Turning it on

1. Open **Settings → Intro & Credits**. Choose what to find under **What to detect** and where to look under **Where to
   check**. These settings are shared by every server.
2. Open **Servers**, edit a server, and turn on **Processing → Intro & Credits → Send Intro & Credits markers to this
   server**.
3. Set up what that server needs (see the table below).
4. On the server's **Libraries** tab, switch on libraries in the **Intro & Credits** column.

| What to detect | Where it applies |
|---|---|
| **Intros** | TV episodes |
| **Credits** | TV episodes and movies |
| **Recaps** | Jellyfin only, off by default |

| Server | What it needs |
|---|---|
| Plex | [Database access](#plex-writing-straight-into-plexs-database) |
| Jellyfin | [The Media Preview Bridge plugin](#jellyfin-the-media-preview-bridge-plugin) |
| Emby | [The Media Preview Bridge for Emby plugin](#emby-the-media-preview-bridge-for-emby-plugin) |

The server switch is off for every server until you turn it on. The **Intro & Credits** library column is separate from
**Previews**. Sports libraries start off, and Plex Photo libraries aren't supported.

Turning the server switch off, or revoking the Plex database-write confirmation, applies at once, even to a running job.

### Sources and the publish rule

**Settings → Intro & Credits → Where to check** lists the sources in the order they're checked. Drag to reorder.

| Source | What it's good for |
|---|---|
| Chapters inside the file | Free, and exact when present. |
| TheIntroDB | Online, TV and movies. Off by default. See [TheIntroDB](#theintrodb). |
| IntroDB.app | Online, TV only, no key. |
| SkipDB | Online, free, matched to your file's length. |
| Matching audio across a season | TV intros. Finds the theme tune a season's episodes share. |
| On-screen credit text | Finds the credit roll from text near the end of the file. |
| Markers already on your servers | A second opinion only. |

Matching audio runs on the CPU of the worker that runs the file. It needs an ffmpeg with chromaprint, which the amd64
Docker image has.

On-screen credit text runs on a GPU worker's GPU if the GPU passes a quick self-test. Otherwise it runs on the CPU.

On-screen credit text has these weak spots:

- TV recordings with a channel logo or other graphics. It can skip into the story.
- Sports broadcasts. It can put credits on them.
- Text that stays on screen through most of the ending, such as a burnt-in timecode. It gives no answer.

A download that was cut short isn't read again until it changes. A file that times out waits a day, unless it changes or
you **Re-detect** it.

### How it decides<a id="agreement-and-order"></a>

Intros, credits and recaps are each decided on their own. A marker is published when one of these is true:

- A chapter in the file has it, and no two other sources agree on something different.
- Two independent sources agree. Intro ends must be within 5 seconds, or credits starts within 10 seconds.
- One source that reads your file has it: on-screen credit text for credits, or matching audio across a season for
  intros.

The source higher in your order usually supplies the times. IntroDB and TheIntroDB count as one source.

#### Chapter names that count

On a TV episode, a chapter named `Ending` counts as credits. On a movie it doesn't. `End` alone never counts.

An intro chapter far longer than the rest of the season's needs another source to agree.

#### Short openings at the start of a file

Matching audio can find an opening of 10 to 20 seconds at the very start of a file. That needs one of these to confirm it:

- the show's name on screen
- IntroDB or TheIntroDB
- the show's other episodes

An opening shorter than 10 seconds there gets no intro from matching audio alone.

#### What is never published

- Credits from IntroDB, TheIntroDB or SkipDB alone.
- An intro from one of those alone. Your files have to confirm it (see [season audio](#season-audio)).
- An intro that runs to the end of the file, or is longer than 5 minutes.
- Credits that start before the last quarter, unless your [window](#where-to-look-for-credits) reaches further.
- Movie credits that start more than 15 minutes before the end (a tenth of the length on a film over 2½ hours), unless
  your window reaches further.
- An intro that starts after 35% of the file without two separate proofs.

#### When sources contradict each other

Sometimes sources that agree contradict a chapter or each other, and neither matching audio nor credit text settles it.
Then only the part they share is used. For credits that means the latest start.

A server that already has its own marker of that type keeps it, and nothing is written.

A marker you lock is never replaced by detection ([Adjusting, adding and locking markers](#adjusting-adding-and-locking-markers)).

#### Server markers

Markers already on a server never publish on their own. They can:

- confirm another source, except matching audio
- shorten a skip
- move a credits start later
- add credits that the server marks again after a scene

A Plex item's markers aren't used for a file when the item has another version more than 2 seconds longer or shorter.

If you reset the app's config folder, or remove and add a Plex server again, markers this app wrote earlier count as
Plex's own. After you remove another plugin's markers from Jellyfin, **Re-detect** the file.

#### Credits over an episode's last scene

When the last scene is still playing behind an episode's names, the skip aims to start after it. If a scene follows the
credit roll, the skip stops at the last credit.

**Skip Credits** can still jump over a quiet closing scene that runs to the end of the file, or one longer than 75
seconds.

#### Season audio

Season audio compares an episode with the video files of the same season in its folder. A season split over several disks
counts as one.

- It finds intros up to 2 minutes long. Chapters and online databases can give up to 5 minutes.
- It can confirm an intro that only an online database lists.
- A new season's first episode is compared with a few episodes of the previous season. The Inspector shows this as
  **Previous season audio**, which never publishes on its own.
- A season with one episode and no earlier season gets no intro from season audio.
- An intro still playing 15 minutes into the file is left out unless an online database lists it.

An episode can get its intro on a later job, once other episodes have been checked. Once one episode has a marker,
**Publish** in the [Season view](#season-view) checks the other episodes it lists again.

Saved fingerprints take up to about 28 KB per episode.

#### Where to look for credits

**Advanced → Where to look for credits** sets how far from the end of a file to search for credit text. **TV episodes** and
**Movies** are set separately, to **Automatic** or 5, 10, 15, 20 or 30 minutes.

**Automatic** reads at least the last 7½ minutes of an episode and 15 of a movie (the last tenth of a longer file). It
reads further back while credits are still rolling.

Raise it only if your credits start earlier than that. A longer window takes longer for every file, and changing it reads
files again. Locked markers don't change.

#### TheIntroDB

TheIntroDB works without a key (500 lookups a day). Add your own free **API key** to raise the limit. The key is masked
(`****`) and never logged.

Settings shows how many of today's lookups are used. When the limit runs out, files checked without TheIntroDB are tried
again by the next Intro & Credits job that includes them after it resets.

After 3 of a show's episodes come back empty, TheIntroDB isn't asked about that show for 7 days. **Re-detect** always
asks. For a show in DVD, absolute or another non-default episode order, it is asked only when your server has the episode's
TheTVDB id.

##### Sharing with TheIntroDB

To share what this app finds:

1. Add your own TheIntroDB key.
2. Turn TheIntroDB on.
3. Turn on **Share times this app finds**.
4. Under **What to send**, pick one option.

| What to send | What happens |
|---|---|
| **Times from chapters in the file, and times you set** | Chapter times wait 24 hours so you can fix them in the Inspector first. Times you set are sent at once. |
| **Only times you set in the Inspector** | Nothing from chapters is sent. |

This app sends intro, credits, recap and preview times under your account, only where TheIntroDB shows no times for that
section. Each request carries:

- the title's id
- the times
- the file's length, when it is between 5 minutes and 6 hours
- for an episode, the season and episode numbers, your server's episode order and the TheTVDB id

It never sends file paths, file names or server names.

These are never sent:

- Times from TheIntroDB, IntroDB.app, SkipDB, a server's markers, credit text or season audio, including times you set
  that match them.
- Specials, multi-episode files and episodes your server has no TheTVDB id for.
- Sections shorter than 5 seconds, intros over 5 minutes, recaps over 20, and credits or previews over 30.

Sending happens at the end of each Intro & Credits job, once per section. Later changes aren't sent.

Turning sharing on also shares files checked earlier, when a job next includes them. The Inspector shows what happened to
each file. Settings shows how many were sent today, how many are waiting and how many TheIntroDB already had.

#### Checking again

A database that had no entry for a file is asked again after 14 to 28 days, by the next job that includes the file. For
regular re-checks, create a schedule with **Intro & Credits** ticked under **Automation → Schedules**.

After an update that improves detection, older results stay until you redo them
([After an upgrade, will files be redone?](faq.md#after-an-upgrade-will-files-be-redone)). No redo changes a locked marker.

| Where | What it redoes |
|---|---|
| **Redo them** on the card in the bell, or **Redo** under **Settings → Intro & Credits** | Every library |
| **Redo** on [Library Health](#library-health) | One library |

When a file is replaced by one of the same length and no source finds a marker in the new one, the old marker stays.
The exception is a marker that only season audio or credit text found: it goes when a newer version of that check finds
nothing in the new file.

### When nothing is found

The app writes nothing for that type. The file shows **No markers found** with the reason. If the other type was sent, it
shows **Markers written**, with the reason in the Files panel.

- To ask every source again, click **Re-detect** in the [Inspector](#inspector). **How it was decided** there shows what
  each source found.
- To place the marker by hand, use **Adjust** (see below).

For a wrong marker, adjust it in the same place, or use the Inspector's **Reset** menu.

### Adjusting, adding and locking markers

Open the file in the [Inspector](#inspector) (**Tools → Inspector**). **Adjust** appears once a job has checked the file.

1. Click **Adjust**. It shows frames from the video, one second apart, around each edge.
2. Set each edge: click the frame where it belongs, step with **‹ 1s** and **1s ›**, or type the time.
3. Click **Save and send to …**, or **Cancel** to discard.

For a type nothing was found for, use **Add intro** or **Add credits** and move the edges to where it is.

- Saving locks the marker and publishes it to every server that has the file and has Intro & Credits on. Jobs leave it
  alone.
- Your times are saved even if a server fails. A High-priority job then sends them.
- **Lock**, beside **Adjust**, locks and publishes the times the app already decided.
- **Back to automatic** drops the lock. The next check, or **Re-detect**, decides those types again.
- Your marker wins over **Keep Plex's** and **Keep Emby's**.
- Detection never makes a preview marker, but you can add one. Only Jellyfin shows recaps and previews.

#### Season view

For a TV episode, the Inspector has a **This episode** / **Whole season** switch. **Whole season** lists each episode with:

- its intro (blue) and credits (orange)
- the sources
- a lock icon if you locked a marker
- one dot per server

| Dot | Meaning |
|---|---|
| Green | The server shows this app's markers. |
| Amber | Waiting. |
| Red | Failed. |
| Grey | Off, skipped or nothing sent yet. |

The view shows this app's records. Use **This episode** to see what a server shows now. A season of more than 40 episodes
lists the 40 nearest.

**Publish N to M servers** creates a job for the listed episodes. Decided ones go to every server that doesn't show them
yet, and the rest are checked again.

### Plex: writing straight into Plex's database

Plex has no API or plugin system for markers, so this app writes them into Plex's own database. Plex doesn't support this.
You turn it on yourself and confirm it once for each Plex server.

#### What Plex markers need

- **The same machine.** Run this app on Plex's machine, or run a
  [Plex database node](#plex-on-another-machine-the-plex-database-node) next to Plex. A network-mounted database stays
  read-only, because the database can't be written safely over a network share.
- **Identical paths.** Map Plex's config folder into both containers from the same host path.
- **Plex Pass**, on the server and for viewers (or their Plex Home). Without it Plex hides all markers, even ones already in
  its database.

The app proves it shares Plex's machine only if both open the database through the exact same path. On Unraid, don't mix
`/mnt/user` and `/mnt/cache` between the two containers.

The app is tested against Plex 1.43. If a Plex update changes the database's shape, the app stops writing and shows a
message.

#### Keep Plex's marker settings on

Don't turn off a library's own **Intro markers** or **Credits markers** setting (Edit library → Advanced). While it is off,
Plex hides every skip marker of that type in the library, this app's included. **Servers → Edit → Setup Health** shows such
a library under **Must fix** with a **Turn on** button.

To stop Plex detecting on its own, set its server-wide **Generate intro video markers** and **Generate credits video
markers** (Settings → Library) to **Never** instead ([Setup Health](guides/previews-readiness.md#intro-credits)).

#### When Plex replaces this app's markers

If Plex's own detection analyses an item again, it can replace this app's markers. The next Intro & Credits job that checks
the file notices. The server's **When Plex has its own markers** setting then decides:

| Setting | What happens |
|---|---|
| **Use this app's markers** (default) | This app writes its markers again. |
| **Keep Plex's** | Plex's markers of that type stay, and this app writes only the types Plex has none of. |

**Keep Plex's** lasts, also through **Re-detect**, until you switch to **Use this app's markers** or Plex has none of
that type. Even with it on, Plex's markers are replaced when:

- they can't fit the file (they run past its end, or have no length)
- they were detected for an earlier file at that path, and this app has an answer for the new one
- you adjust or lock a marker in the Inspector

Emby works the same way with **Keep Emby's**.

### Plex on another machine: the Plex database node

If this app and Plex run on different machines, run a **Plex database node** next to Plex, with Plex's config folder
mounted. Without it that Plex stays read-only for markers.

On one machine you need a node only when Plex is installed on Windows or macOS and the app runs in Docker Desktop (see
[Plex on another machine](#plex-on-another-machine)).

[Set up a Plex database node](remote-nodes.md#set-up-a-plex-database-node) has the steps. **Add node** gives you the command
to run beside Plex. You still confirm the database write when you turn on Intro & Credits.

The node's card on the **Nodes** page shows its state. The app needs node version 1.3.0 or newer and says which side to
update.

**Not confirmed** on the server's **Connection** tab means the node reports a new id. Type its key again on the node's
**Settings** tab.

While the node isn't answering, markers wait and the next Intro & Credits job sends them. The node also serves
[chapter thumbnails](#plex-chapter-thumbnails), [loudness](plex-loudness-normalization.md),
[voice activity](plex-subtitle-auto-sync.md) and Library Health's database counts.

### Jellyfin: the Media Preview Bridge plugin

Jellyfin has no core API for markers. The **Media Preview Bridge** plugin, the one used for trickplay, also handles them.

The **Processing** tab shows whether it's installed and its version, with an **Install** or **Update** button. Viewers see
Skip Intro, Skip Credits, Skip Recap and, for a preview you added, Skip Preview.

### Emby: the Media Preview Bridge for Emby plugin

Emby has no API for markers, so the **Media Preview Bridge for Emby** plugin stores them as Emby's own intro and credits
chapter markers. It never changes the file's own chapters. It puts the markers back when a metadata refresh deletes them.

The API key or user this app uses for Emby needs administrator rights.

#### Install the Emby plugin

The **Processing** tab shows whether the plugin is installed and its version. **Install** appears when Emby's plugin catalog
lists it. It installs the plugin and restarts Emby.

#### Install the Emby plugin by hand

Use **Install by hand** when the catalog doesn't list the plugin.

1. From the plugin's GitHub release (tags `emby-plugin-v…`), download the DLL for your Emby version:
   `MediaPreviewBridge.Emby-4.11.dll`, `MediaPreviewBridge.Emby-4.10.dll` or `MediaPreviewBridge.Emby-4.9.dll`.
2. Rename it to `MediaPreviewBridge.Emby.dll`.
3. Copy it into Emby's `plugins` folder (`/config/plugins` in the official Emby container).
4. Restart Emby.

#### What Emby viewers get

| Your Emby | **Can show** reads | Skip Credits |
|---|---|---|
| 4.11.0.14 or newer, newest plugin | **Intro · credits** | A scene after the credits stays. |
| Older | **Intro · credits start** | Always skips to the end of the file. |

For markers sent before you updated, **Check servers** adds the credits end.

- Viewers can skip intros only when the Emby server has an active Emby Premiere key. Without one, Emby shows "Skip Intro" a
  few times and then asks for Premiere.
- The credits "Up Next" prompt works either way.
- Emby has no button for recaps or previews.
- **When Emby has its own markers** works like Plex's setting. Emby's own come from its intro detection (Emby Premiere) or
  another plugin.
- Each version of a video is its own Emby item and gets its own file's markers.

### Multi-version Plex items

A Plex item with several versions (a movie in two cuts, an episode with two releases) has one set of markers. A type shows
only once every version has one and they agree within 2 seconds. A newly added version hides the item's markers until it is
checked.

Jellyfin and Emby versions each get their own.

### Checking the servers still show them

Plex's own detection, or a server rescanning a replaced file, can drop this app's markers. Before a job reports a file
**Up to date**, it reads back what the server shows and writes the markers again if they're gone or different.

- **Markers written** means the job changed what the server shows.
- If a server can't be read, the file stays **Up to date** and the job ends with a "Couldn't check what N file(s) show"
  warning.

When a webhook job publishes to a replaced file, a **Verify: …** job checks it again at least 10 minutes later, because
servers often rescan. There is none when the retry count under **Settings → Processing options → Retry policy** is 0.

In the Inspector, **On your servers** says what each server shows now. **Check Intro & Credits now** checks a file no job has
looked at.

### Check servers

**Intro & Credits · Check servers** reads back everything this app has published and sends again what is missing or changed,
unless that server is set to keep its own.

- It runs daily at 04:30 (you can change the time) while Intro & Credits is on for a server.
- It waits while processing is paused.
- It runs at Low priority, one at a time, up to 500 files per job. The rest follow on a later job.

To run it now, click **Run now** on the **Check servers** card under **Automation → Schedules**, or call:

```
POST /api/markers/reconcile
```

A publish that failed is tried again after 1, 2, 4, 8 and 16 days, then by the next job that includes the file.

### Webhook follow-ups

A webhook creates a separate job for each feature that is on for the file's library: previews, Intro & Credits, Plex
loudness and Plex voice activity.

A file that no library holds (often a missing path mapping) gets no job. Webhook activity shows it as ignored, and the log
says which path mapping it likely needs.

The Intro & Credits job starts after the webhook delay. These publish to that one server only:

- a webhook pinned to one server (`/api/webhooks/server/<id>`, or `?server_id=`)
- an Emby or Jellyfin webhook
- a **Recently added** scan of Emby or Jellyfin

Anything else goes to every server with Intro & Credits on.

A file that isn't on disk or in a server's library yet is retried as previews are
([Retries and attempts](#retries-and-attempts)). The job stays one row, **Pending** with a **Retry 1/5** chip, and **Retry
now** starts it at once. Files from the same sender or season that arrive while the job waits join it.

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

Each line about a file starts with its title. Times are the container's local time.

| In the log | Meaning |
|---|---|
| **(asked now)** | This job asked the source. |
| **(saved \<date\>)** | It reused a stored answer. |
| "not needed (already decided)", "skipped (daily limit reached)" | Why a source wasn't asked. |
| **Decided** | Each type and the sources behind it, or why nothing was found. |
| A line starting with a server's name | What was added, replaced, kept, waiting or failed. |

A file with nothing new writes no lines unless the log level is **DEBUG**.

A job's per-server results show **Decided by**: how many files each source decided
([Decided-by counts](reference.md#decided-by-counts)).

### Troubleshooting Intro & Credits

To check whether a server can receive markers now, open **Edit → Processing → Intro & Credits** for that server.

#### Server tab says Intro & Credits is off or unconfirmed

| What you see | What to do |
|---|---|
| "Intro & Credits is off for this server" | Turn on **Send Intro & Credits markers to this server**. |
| "Confirm the Plex database write to turn this on" | Read the dialog and click **Enable for Plex**. |

#### Plex Pass: Not active, or Plex can't be reached

| What you see | What to do |
|---|---|
| "Can't reach Plex to confirm Plex Pass, so markers wait until Plex answers" | Plex is probably restarting. Affected files are tried again. |
| Red **Not active** next to **Plex Pass** | Add Plex Pass to this Plex server. Plex hides all markers without it. |

#### "Plex's database is on a network share" or an unrecognised disk

For "Plex's database is on a network share (…)":

- Run this app on Plex's machine, or run a [Plex database node](#plex-on-another-machine-the-plex-database-node) next to
  Plex.
- If the message says "where the Plex database node runs", fix the node's mount.

For "…a filesystem this app doesn't recognise as a local disk (…); Plex stays read-only", check the mount. If the disk is
local, open an issue.

#### "Plex is running, but not with the database file this app sees"

This also covers "Plex doesn't have its database open through this folder right now…".

1. Start Plex.
2. Map its config folder into both containers from the identical host path.

#### "Plex hasn't created its marker tag yet"

Run Plex's intro or credits detection on any item, then check again.

#### "Plex data has an unknown shape" or "more than one marker tag row"

Update this app. If it still happens, open an issue with your Plex version.

#### "Plex's database was busy" or "Another task is still using this Plex database"

- With **Retry count** above 0, the job tries the file again after 3 minutes, up to 3 times, and then after its other files.
- With **Retry count** at 0, the next job tries it.

If it keeps happening, schedule Kometa and other tools that write to Plex's database outside your Intro & Credits jobs.

#### "can't write" or "the folder is read-only" for Plex's database

| What you see | What to do |
|---|---|
| "This app (user N) can't write …" | Set the app's `PUID` and `PGID` to the user that owns Plex's files. |
| "The Plex database node (user N) can't write …" | Set the node's `PUID` and `PGID` to that user. |
| "… the folder is read-only." | Mount Plex's config folder read-write (no `:ro`). |

#### Jellyfin or Emby plugin and connection messages

| What you see | What to do |
|---|---|
| **Not installed** or **Update needed** | Click **Install** or **Update**. For Emby without a catalog listing, [install by hand](#emby-the-media-preview-bridge-for-emby-plugin). |
| "Can't reach …" | Check the server is up and reachable from this app. |
| "… rejected this server's credentials; reconnect it" | Reconnect the server on the **Servers** page with an administrator account or API key. |
| "… needs administrator rights" | Reconnect the server on the **Servers** page with an administrator account or API key. |

#### Emby shows "Unlock Feature" on Skip Intro

The **Emby Premiere** row on the server tab reads "Viewers can't skip intros…". Add an Emby Premiere key to the Emby
server. The tab notices it within an hour.

#### Settings shows Not available on a source

| Source | What to do |
|---|---|
| **Matching audio across a season** | Use the amd64 Docker image. The arm64 image and some custom ffmpeg builds lack chromaprint. |
| **On-screen credit text** | Use the Docker image. A check that timed out clears itself after 10 minutes. |

#### Credit text is read on the CPU on a GPU host

The log says "Credit text detection on … : CPU". Check the GPU is passed into the container. If the reason is "this app can't read credits on this type of GPU", there is
nothing to fix. The arm64 image always uses the CPU.

#### Log: "read on the CPU until the app restarts" or a GPU crash

Files are read on the CPU. Check the host's kernel log (`dmesg`). Include the "Credit text details for a bug report" line
if you open an issue.

If the log shows "GPU HANG" on an Intel Tiger Lake or Alder Lake GPU, add `i915.enable_guc=3` to the host's kernel options.

On Unraid:

1. Add it to the `append` line of the flash drive's Syslinux config.
2. Reboot.

On other Linux hosts:

1. Add this line to `/etc/modprobe.d/i915.conf`:

   ```
   options i915 enable_guc=3
   ```

2. Rebuild the initramfs.
3. Reboot.

#### Credits decoding doesn't match the reference decode

The log says "Credits decoding on … doesn't match the reference decode". For a decode error, check the GPU is passed into the container. If frames differ, open an issue with the line.

#### Log: fingerprint ffmpegs or ffprobes "are still stuck"

Check the media mount (NFS or SMB) responds. The files are tried again on the next job.

#### A file shows Waiting, Skipped or Failed

These appear on a file's row in the job's Files panel or the Inspector.

| What you see | What to do |
|---|---|
| **Waiting**: "Emby doesn't show which of this item's versions is this file yet…" | Wait for Emby's scan. If it stays, fix the server's path mappings. |
| **Skipped**: "This server was removed" or "This server is turned off on the Servers page" | Turn the server back on, then run the library or **Re-detect** the file. |
| **Skipped**: "Intro & Credits is off for this server" or "This library isn't selected for Intro & Credits on this server" | Turn it back on, then run the library or **Re-detect** the file. |
| **Skipped**: "This file is excluded on this server" | Remove that server's exclude path if it's wrong. |
| **Failed**: "This file is Emby item 55, another version of item 53; markers not written" | Check how Emby grouped this item's versions. |
| **Failed**: "Couldn't read this server's saved settings (…)" | Check the config volume and the log. |

#### "File not found on disk" or "weren't found on disk"

Check the disk is mounted and check the server's path mappings. Markers of a missing file are kept, and follow a file you
move.

#### TheIntroDB sharing or lookup limit messages

| What you see | What to do |
|---|---|
| "Couldn't share with TheIntroDB: it refused your key." | Check the key under **Settings → Intro & Credits**, then run a job. Waiting times stay queued. |
| "Couldn't share with TheIntroDB: your TheIntroDB account is locked." | Contact TheIntroDB. A new key won't help. |
| "TheIntroDB's daily lookup limit was reached…" | Run a job after the reset time, or add your own key for a higher limit. |

> [!NOTE]
> Rolling back to a version before Intro & Credits needs an extra step. See
> [Rolling back to a previous version](#rolling-back-to-a-previous-version).

---

## HDR & Dolby Vision

HDR previews are tone-mapped to SDR (standard dynamic range) automatically. NVIDIA users should set `NVIDIA_DRIVER_CAPABILITIES=all` (see below). More in [HDR and Dolby Vision thumbnails](hdr-dolby-vision-thumbnails.md).

| Format | What happens |
|--------|--------------|
| HDR10, HLG, HDR10+ (without Dolby Vision) | Tone-mapped to SDR with the algorithm you choose. |
| Dolby Vision Profile 7 or 8 | The HDR10 or HLG layer is tone-mapped. No Vulkan needed. |
| Dolby Vision that declares an SDR curve (such as BT.709), not Profile 5 | Processed as plain SDR. |
| Dolby Vision Profile 5 (no fallback layer) | Depends on your GPU (below). |

### Tone-map algorithm

Set it in **Settings → Processing options → Thumbnails → HDR tone mapping**. The choices are `hable` (default), `reinhard`, `mobius`, `clip`, `gamma` and `linear`. If HDR previews look too dark, try `reinhard`.

### Dolby Vision Profile 5

| GPU | Profile 5 |
|---|---|
| Intel iGPU or Arc | OpenCL tone mapping, no Vulkan needed. |
| NVIDIA | CUDA tone mapping, with Vulkan as the fallback. |
| AMD Radeon | Needs a hardware Vulkan driver. Untested. |
| Apple silicon (macOS worker node) | The node's GPU only. See [limits](hdr-dolby-vision-thumbnails.md#limits). |
| CPU only | Previews have a green and purple tint. |

> [!IMPORTANT]
> NVIDIA users: set `NVIDIA_DRIVER_CAPABILITIES=all` (or include `graphics`). Without it, Profile 5 files get a green and purple tint if CUDA tone mapping fails or isn't in your FFmpeg.

To set it:

1. Add this to your `docker run` command (or add the variable under `environment:` in your compose file).

   ```bash
     -e NVIDIA_DRIVER_CAPABILITIES=all \
   ```

2. Recreate the container.

`compute,video,utility,graphics` also works. If the warning says none of NVIDIA's graphics driver files are in the container, see [NVIDIA graphics files missing from the container](hdr-dolby-vision-thumbnails.md#nvidia-graphics-files-missing-from-the-container).

---

## Troubleshooting

### Job problems

| What you see | Cause | What to do |
|---|---|---|
| **Failed**: "N of M item(s) weren't found on disk" | The files were deleted or renamed, the disk isn't mounted, or a path mapping is wrong. | Open the Files panel for each file's reason. Check the disk and the server's [Path mappings](reference.md#path-mappings). |
| **Completed with warnings**: "N file(s) weren't found on disk" | The same, for some of the files. | Look for **Not found** in the Files panel. |
| **Completed with warnings**: "N file(s) partly failed" | One server got the result and another failed. | Open each **Partly failed** file in the Files panel to see which server failed and why. |
| "N file(s) still need attention after N retries" | The server hadn't added the files to its library by the last retry. | Wait for the next scheduled scan, or see [below](#files-that-still-need-attention). |
| **Waiting to start** | Three other jobs are listing their files. | Wait. It starts when one of them finishes, and High-priority jobs go first. |
| **Waiting for a free worker** | Every worker for this job type is busy, or the job is paused. | Wait, add workers in **Settings → Workers**, or **Resume** the job. |
| The job keeps waiting for workers | No worker group can run it now. | Read the reason on the job, then see [below](#jobs-that-keep-waiting-for-workers). |
| New jobs start after you paused | You paused one job or node, or lowered a worker count. | Use **Pause** in the **Workers** header. |

#### Files that still need attention

If this keeps happening:

- Check that the file is in a library folder the server scans.
- Raise **Retry count** or **Initial retry delay** under **Settings → Processing options → Retry policy**.

#### Jobs that keep waiting for workers

In **Settings → Workers**, check that a group which allows this job type is:

- switched on
- inside its hours
- using a GPU or CPU that works

Loudness analysis and voice activity need a CPU device.

### Folder and connection problems

| What you see | Cause | What to do |
|---|---|---|
| "The Plex config folder has no Media/localhost folder", or a write to it is refused | The `/plex` mount is wrong or read-only, or doesn't match the **Plex config folder** on the **Servers** page. | [Check the folder you mounted](#check-the-plex-config-folder). |
| "isn't Jellyfin's config folder, or it isn't mounted" | Off-media trickplay is on, and Jellyfin's config folder isn't where the app looks. | Mount it read-write at the path on the server's **Connection** tab. |
| `Connection failed` on a server card | The URL or token is wrong, or the server is down. | Use the server's IP address, not `localhost`. Check that the server is running. |
| **Can't read a media folder** | A share or disk is offline, wasn't mounted when the container started, or has hung for 30 seconds. | Check each folder the card names, its volume mount and its [path mapping](reference.md#path-mappings). |
| **Worker groups switched off** | A worker group in `settings.json` has a value this app can't use. | Add the group the card names again under **Settings → Workers**. |

#### Check the Plex config folder

The folder must contain `Cache`, `Media` and `Metadata`:

```bash
ls -la "/path/to/Library/Application Support/Plex Media Server"
```

**Setup Health** checks it for each Plex server.

### Webhook problems

| What you see | Cause | What to do |
|---|---|---|
| The webhook returns `401` | The token is wrong or missing. | Leave **Username** empty and put your access token or webhook secret in **Password**. |
| Radarr or Sonarr can't reach the URL | A network or host name problem. | Use the host's IP or a Docker host name, not `localhost`. Check the firewall and port `8080`. |
| The test passes but imports create no job | The import events or webhooks are off. | Turn on **On Import** (Radarr) or **On File Import** (Sonarr), and **Enable webhook processing** in **Automation → Triggers**. |
| The log says "the payload didn't carry a file path" | Something changed the webhook's body. | Send Sonarr's standard body. A template or proxy must keep `episodeFile.path`, or `series.path` and `episodeFile.relativePath`. |
| New files are imported but get no previews | The server hasn't added the file yet, its library is off, or a path mapping is wrong. | Raise **Delay before processing**. Check **Libraries** and **Path mappings** under **Servers → Edit**. |

### GPU problems

| What you see | Cause | What to do |
|---|---|---|
| `VAAPI device … permission denied` | The container can't open the GPU. | Pass the whole `/dev/dri` folder to the container. If you already do, run `ls -l /dev/dri` on the host and check that the device's group can read and write it. |
| Green and purple Dolby Vision Profile 5 previews on Intel or AMD | The container has no GPU it can use for them. | Add `--device /dev/dri:/dev/dri`. |
| Green and purple Dolby Vision Profile 5 previews on NVIDIA | CUDA tone mapping failed and there is no Vulkan. | Set `NVIDIA_DRIVER_CAPABILITIES=all`. If that doesn't help, start the container with `--runtime=nvidia`. |

### Debug logging

For a problem that keeps happening, set **Settings → Logging → Log level** to `DEBUG`. It applies at once. The `LOG_LEVEL` environment variable is read only on the first start.

---

## Back up and restore

**Settings → Backups → Full backup** has two buttons.

| Button | What it does |
|--------|--------------|
| **Download backup** | Saves one zip of your settings, schedules, webhook history, access token and Intro & Credits data. |
| **Restore from backup** | Puts the files from such a zip back. |

Job history, logs and caches aren't in the zip.

> [!WARNING]
> The zip holds your server tokens, access token and webhook secret. Store it where only you can read it.

### Restore a full backup

1. On a new install, finish the setup wizard first (or click **Skip for now**).
2. Open **Settings → Backups** and click **Restore from backup**.
3. Pick the zip.
4. Restart the container. The Intro & Credits data goes back in when it starts.

After a restore, you, your scripts and your webhooks need the access token from the backup, unless `WEB_AUTH_TOKEN` is set.

Your current files are backed up before the restore. The **Backups** list on the Settings page can put your old settings, schedules and webhook history back.

## Rolling back to a previous version

Going back to an older version is manual. A version refuses to start against settings saved by a newer one, so you don't lose data.

> [!WARNING]
> Going back to a version from before Intro & Credits existed? Do the [extra steps](#rolling-back-to-a-version-without-intro--credits) before you stop the container.

To go back from a release that changed the settings format:

1. Stop the container.

   ```bash
   docker stop media-preview-generator
   ```

2. Go to your config folder and list the backups. Find the ones from before the upgrade.

   ```bash
   cd /your/config/dir
   ls settings.json.*.bak schedules.json.*.bak
   ```

3. Restore `settings.json` (required). `<N>` is the settings format number you upgraded from.

   ```bash
   cp settings.json.pre-v<N>.bak settings.json
   ```

4. If you use schedules, restore `schedules.json` from before the upgrade.

   ```bash
   cp schedules.json.<timestamp>.bak schedules.json
   ```

5. Start the older app version that wrote those files.

   ```bash
   docker run ... your/image:older-tag
   ```

### Which backups the app keeps

| Backup | When it is made | Kept |
|--------|-----------------|------|
| `settings.json.pre-v<N>.bak` | Before an upgrade changes the settings format | Never deleted |
| `<file>.<timestamp>.bak` | Before each save of a JSON file | Newest 10 of each file |

The **Settings migrated** notice names the `pre-v<N>` copy. Timestamps are UTC, such as `settings.json.20261002-071500.bak`.

If you may roll back later, copy your `schedules.json` backup from before the upgrade somewhere safe. You can change how many are kept in **Settings → Backups**. `jobs.db` has no backup, so an older job database comes only from your own snapshot of the config folder.

### Rolling back to a version without Intro & Credits

The older version runs a leftover Intro & Credits job, or an Intro & Credits schedule, as a full preview scan of its libraries. While the newer version is still running:

1. On the Dashboard, cancel every pending or running Intro & Credits job.
2. Open **Automation → Schedules** and delete (or disable) every schedule with the **Intro & Credits** badge.
3. In the steps above, keep the current `schedules.json`. Restoring an older one brings the schedules back.

Editing `schedules.json` by hand isn't enough, because the older version also starts the jobs stored in `scheduler.db`.

Markers already written to Plex, Jellyfin or Emby stay there. The older version can't write or read them.

### Rolling back the Intro & Credits database

An older version can't open the Intro & Credits database after it was upgraded. It logs "markers.db was created by a newer version". Your settings and previews are unaffected.

1. Stop the container.
2. In `/config`, put `markers.db.pre-v4.bak` back as `markers.db`.

The app made that copy before upgrading the database. What Intro & Credits stored since the upgrade is lost.

### Rolling back a multi-server install

A multi-server install can't go back to a single-server release without losing the second and third servers' settings. The older release refuses to start against a newer `settings.json`, and its log message says where the backups are.

---

## Support

Open a [GitHub issue](https://github.com/stevezau/media_preview_generator/issues).

---

[Back to Docs](README.md) · [Main README](https://github.com/stevezau/media_preview_generator/blob/dev/README.md)
