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

To test a path mapping, open the **Paths** step, paste a path under **Check a real file** and choose **Check file**. It
shows the container path and whether that file can be read. It doesn't check which library owns the file: run a one-file
job for that.

### Open the dashboard

Open `http://YOUR_SERVER_IP:8080` and sign in with your [access token](getting-started.md#authentication-token).

The version you're running is under the app's name in the top bar. A dot beside it means a newer version is out: a newer
release or, on the `:dev` image, a newer `dev` commit. Click the version for the release notes. The **Tools** menu
holds the **Inspector**, **Library Health**, **Logs** and **Webhook activity**.

### Dashboard

Jobs have a priority: **High**, **Normal** or **Low**. Change a waiting job's priority from the **Priority** menu in its
row. Priority decides who gets the next free worker, file by file: a High job overtakes a running full scan without
cancelling it, and the scan gets no new files until the High job is done. Jobs of the same priority take turns.

At most 3 jobs start up (load settings and list files) at a time. The others show **Waiting to start**, highest priority
and then oldest first. A job that no open worker group can run waits without holding up other jobs. A schedule that comes
due while its previous job is unfinished reuses that job.

Once the jobs in your job history have made 1,000 new previews, the Dashboard asks for a GitHub star. History is kept for 30
days unless you change it. **Dismiss**, **Star on GitHub** and **Star** in the top bar each hide the card for good.

### Choosing media for a library scan

In **Start new job**, select your libraries and open **Filter media**:

- **Added to library**: any time, the last X days, or a date range including both ends, in the app's timezone. It is the
  date your server added the item.
- **TV shows**: all seasons, or the most recent X available seasons of each show (1 when you turn the limit on).
  Specials are left out.
- **Movies**: all release years, or an inclusive year range. Leave either end blank for an open range.

Every filter that applies must match. If season 10 is the latest but only season 9 was added in the last 7 days,
"latest 1 season" with "last 7 days" selects neither.

**Processing order** (newest or oldest added, or random) sets the order within each library for previews, Plex loudness
and Plex voice activity. Intro & Credits always checks a season's episodes together.

The filters work for every job type and for **Whole library** schedules. A "last 30 days" window moves forward with each
scheduled job, and a date range stays fixed. Webhooks, **Recently added** schedules and **Process a file or folder**
don't use them.

### Letting new imports jump the queue

**Settings → Processing options → Job execution → Incoming job priority** sets the priority of jobs from webhooks and
**Recently added** scans. The default is **High**, so a new episode is processed even while a full scan runs. **Normal**
gives first-come, first-served order.

A new **Previews** job you start yourself is **Normal**. **Intro & Credits**, **Plex loudness** and **Plex voice
activity** jobs start at **Low**.

A schedule's **Priority** starts on **Default**: previews use **Incoming job priority** in a **Recently added** schedule
and **Normal** in a **Whole library** one, and the other job types run at **Low**.

### Process a file or folder

**Process a file or folder** runs **Previews**, **Intro & Credits**, **Plex loudness** or **Plex voice activity** on
media you pick. Tick the job types, then search for a show, movie or episode, browse to a folder or video file, or paste
absolute container paths, one per line.

- Previews: **Publish to** limits both the search and the servers published to.
- Other job types: **Search on** limits the search only. Every enabled server that has the file is processed.
- Plex loudness and Plex voice activity need a Plex server and a CPU worker group. They have no option to redo finished
  work.

### The jobs list

**Jobs** opens on **Unfinished**: pending and running jobs, including paused ones and retries. The search box finds jobs
by title or ID, **Filters** narrows by server, library and job type, and the trash menu clears finished jobs. Tick jobs to
cancel or delete several at once. Cancelling a job that is waiting to retry cancels its retries. Click a count on the
**Job statistics** card to show those jobs.

**View logs** opens **Job details**, with the log and a **Files** tab showing what happened to each file.

### Pause and resume

| Control | What it does |
|---|---|
| **Pause** in the **Workers** header | Stops all processing. No new jobs start (manual, scheduled or webhook), and files already running stop where they are and carry on when you resume. It survives restarts. |
| **Resume** in the **Workers** header | Clears your manual pause. A [pause schedule](#pause-schedule) window can still hold processing until it ends. |
| **Pause** / **Resume** on a job row | Pauses that job only, whatever its type. Its running files finish and no new ones start. A schedule's stop time or **Pause** in the Workers header still stops running files where they are. |
| **Pause** / **Resume** on a node's card | Stops new files going to that node. See [Pausing a node](#pausing-a-node). |

Holds you set by hand and holds a schedule sets are independent. Resuming by hand can't clear a schedule stop, and a
schedule start can't clear a manual pause. **Resume** in the Workers header does not resume a job you paused on its own.

### Schedules

Add schedules on the **Automation** page, under **Schedules**, with **Add schedule**:

- **Job type**: each type you tick creates its own job.
- **Libraries**: all, or specific ones.
- **Files**: **Whole library**, or **Recently added** (see [Recently added scan](#option-b--recently-added-scanner-universal)).
  Recently added makes previews only if **Previews** is ticked, and runs the other ticked job types on the files it
  finds.
- **When**: **Specific time**, **Interval** or **Cron expression**.
- **Stop time** (optional): pauses the schedule's running jobs at that time of day.
- **Priority**, and for a whole library **Processing order** and the media filters of **Start new job**.

#### Built-in jobs

The app runs two daily jobs. You can change their time or switch them off, but not delete them.

- **Library Health check** (03:00) counts what each library still needs. It then starts one low-priority catch-up job for
  each Plex library with 500 files or fewer missing previews or chapter thumbnails, covering just those files. A library
  with more is left to your own schedules. The 500 limit is fixed. You can turn the catch-up jobs off on their own.
- **Check servers** (04:30) puts back markers a server lost. It does nothing while Intro & Credits is off for every
  server, and waits while processing is paused. **Run now** works even when it is off. See [Check servers](#check-servers).

### Logs and webhook activity

**Tools → Logs** follows the app's log. **Copy** and **Download** take only the records already loaded and shown.

**Tools → Webhook activity** lists the 100 most recent incoming deliveries, kept across restarts. If the list is empty,
check the filters with **Reset filters**.

### Settings

A server's connection, libraries and path mappings are on the **Servers** page. **Servers → Edit → Setup Health** checks a
server's settings: see the [Setup Health guide](guides/previews-readiness.md).

Most settings, and **Triggers** on the Automation page, save as you edit. Worker groups need **Apply group changes**, and
the pause schedule has its own **Save**.

### Worker groups and availability

**Settings → Workers** (or **Manage groups** on the Dashboard) says which jobs use your hardware, and when. A group has
a name, one or more devices (the CPU or a GPU, on this app or a [node](#remote-nodes)) and an availability: **Always
available** or **Weekly hours**. Each device has its own **Workers** count (1 to 64) and the **Jobs** it may run. A worker
handles one file at a time. Start with one group and add more when devices need different hours.

A CPU device can run every job type. A GPU device can run previews (chapter thumbnails included) and Intro & Credits.
Loudness and voice activity wait until you add a CPU device. Set FFmpeg threads per GPU worker under **Processing options
→ GPU device tuning**.

For example, an **Off-hours** group open daily 01:00 to 07:00 can hold 3 NVIDIA workers for previews and Intro & Credits
plus 10 CPU workers for loudness. For one loudness analysis at a time, give a CPU device 1 worker and allow only loudness.

The **−** / **+** buttons in the Dashboard's **Workers** panel change a device's count at once, down to 1. To use zero
workers, remove the device or disable the group. Neither stops a file that is already running.

Counts from groups that are open at the same time add up, even for the same device. The weekly peak is capped at 64 CPU
and 64 GPU workers per machine (this app, and each node). A waiting job's row says why it is waiting.

Three controls decide when work runs:

| Control | Where | What it stops |
|---|---|---|
| Job schedule stop time | **Automation → Schedules** | Pauses that schedule's jobs, including files being processed. |
| Worker availability | **Settings → Workers** | New files only. Files already running finish. |
| Pause schedule | **Settings → Pause schedule** | All processing, including files being processed. |

Days select when a window starts: Monday 23:00 to 07:00 ends on Tuesday morning. Times are in the app's timezone.

### Routing rules

With both GPU and CPU workers making previews, **Settings → Processing options → Routing rules** sends the files a CPU
handles badly to a GPU. The rules apply to preview jobs started after you change them.

| Rule | Default | What happens to a matching file |
|---|---|---|
| **Dolby Vision Profile 5 needs a GPU** | On | It waits for a GPU worker, even a busy one. A CPU is much slower on these files and usually gets the colours wrong. |
| **HDR prefers a GPU** | Off | It waits for a GPU worker while your CPU workers have other files. An idle CPU worker takes it. |

A CPU worker takes the file anyway when no GPU worker can: the GPU group is off or outside its hours, or the only GPU is
on a node that can't see the file.

### Pause schedule

**Settings → Pause schedule** pauses all processing, including files already running, in weekly windows. Turn on **Enable
pause schedule**, **Add window**, then **Save**.

Scheduled jobs that come due during a window are skipped and not caught up. Webhook and manual jobs are still created and
wait. A **Pause** you set yourself stays until you **Resume**, even after a window ends.

### Retries and attempts

A file is retried when the media server hasn't indexed it yet, or when its failure can be recovered from. **Settings →
Processing options → Retry policy** sets:

- **Retry count**: 0 to 10, default 5. **0** turns retries off.
- **Initial retry delay**: 10 to 300 seconds, default 30. At 30 the waits are 1 min, 2 min, 5 min, 15 min, then 1 h each.
  Other values scale them.

A count of 5 allows up to 6 attempts. A job and its retries are one row. **Retry now** skips the wait, and **Job details** has each attempt's log. When the
retries run out, the job lists the files still missing and the next scheduled scan picks them up.

### Plex chapter thumbnails

Optional images for the chapters Plex already knows about. They need Plex Media Server **1.43.4 or newer**. The app never
changes the video or Plex's chapter times.

1. In **Servers → your Plex → Edit → Processing → Chapter thumbnails**, turn on **Generate chapter thumbnails** and save.
   It is off by default. It lets the app write chapter images and update their references in Plex's database.
2. Open **Setup Health**. The app needs Plex's database on the same machine, or a
   [Plex database node](#plex-on-another-machine-the-plex-database-node) beside Plex, picked under **Edit → Connection →
   Plex database**. Intro & Credits can stay off.
3. In Plex's **Settings → Library → Generate chapter thumbnails**, select **Never**, so Plex doesn't replace these images.
   It covers all Plex libraries. The app checks it but doesn't change it.
4. Run your usual **Previews** job. Schedules and webhooks include chapters while the toggle is on. A normal job fills
   missing or out-of-date chapter images and leaves titles whose images Plex made itself. **Regenerate** rebuilds those too.

Extraction runs on the CPU, even on a GPU worker, and stops after five minutes of active time. These get no chapter thumbnails:

- Dolby Vision Profile 5, and other Dolby Vision with neither an HDR base layer nor an SDR picture.
- A version split into several files. With several versions of a title, the images come from one version, as in Plex.
- A chapter that starts after the video ends.

The job's **Files** panel reports previews and chapters separately: **Ready**, **Waiting for Plex** (Plex hasn't indexed
the file or analysed its chapters yet), **Failed** or **No chapters**, with the reason. If seeking in a video stalls, the
app tries to fill the missing images from its own previews (a frame within 5 seconds of the chapter start), at lower
resolution. **Review chapter warnings** on the
Dashboard opens past jobs that ended with chapter problems, and **Re-run job** starts one again.

Plex can keep showing an old chapter image after it is replaced, even after reloading Plex Web. Plex can also drop the
image references when it re-checks a file: the next Previews job restores them. Turning the toggle off keeps the images
already written. For other problems, see the [chapter Setup Health checks](guides/previews-readiness.md#chapter-thumbnails).

### Automatic GPU to CPU fallback<a id="automatic-gpu--cpu-fallback"></a>

When FFmpeg fails on a GPU (an unsupported codec, a hardware error, a crash or a stall), the file goes to another of your
GPUs, then to the CPU. A read or disk failure stays on its worker. The job log gives the reason, and the worker card shows
**On CPU**.

When one GPU falls back on 5 files in a row, the bell shows **GPU keeps failing: files are running on the CPU** with the
last reason. It clears once that GPU finishes a file. If much of your library never decodes on the GPU, add a CPU worker
group (**Settings → Workers**) so those files go straight to CPU workers.

#### Slow scans on big libraries

A full scan first checks every file for an existing preview. **Settings → Processing options → Library scanning → Files
checked at once** sets how many are checked in parallel. Leave it on **Auto**, raise it if checking is slow on fast
storage, or lower it if a single spinning disk thrashes. It doesn't change the number of FFmpeg processes.

### Automation page

**Triggers** holds the webhook settings and copy-ready URLs ([Webhook integration](#webhook-integration)). **Publish to
which server?** limits the URLs to one server. **Schedules** is under [Schedules](#schedules). The Plex webhook and the
Recently added scan are set up under **Servers → Edit → Webhook & Scanner**
([Auto-trigger from Plex](#auto-trigger-from-plex-no-sonarrradarr)).

### Inspector

**Tools → Inspector** shows one film or episode on one page: its preview thumbnails, its intro and credits on each server,
Plex's loudness measurements and whether Plex has voice activity for it. Search by name, or type a path starting with `/`.
`/inspector?path=<file>` can be bookmarked, and the eye button on a job's file rows opens it. Click a thumbnail to see it
large (**←** / **→** step, **Esc** closes).

Looking changes nothing. Loudness and voice activity are read from Plex: start a job from **Start new job** to analyse
them (see [Plex voice activity](plex-subtitle-auto-sync.md)). **Regenerate preview** rebuilds the preview for every server
that has the file, and **Re-detect Intro & Credits** asks every source again.

**Reset** (next to **Adjust**) asks before each action:

- **Use this app's markers for this file** replaces the markers on every server, including ones a server detected itself
  and is set to keep. **Keep the server's markers for this file** goes back to each server's setting. Neither removes
  markers this app already wrote: they stay until the server detects its own again or a job replaces them.
- **Remove Plex's markers** (one entry per Plex server with markers of its own) deletes those from Plex's database and
  reads the file again. Markers this app sent stay. It needs Plex database writes confirmed on **Servers**, and a
  [Plex database node](remote-nodes.md) when Plex runs on another machine. Plex may detect its own again when it next
  analyses the file.
- **Clear what this app found** forgets everything found for the file, locked and adjusted markers included, and reads it
  again. Servers keep their markers until that job finishes.
- **Delete preview** removes this app's preview from every server. A preview a server made itself stays. Nothing is made
  again until the next job.

**Adjust** reads frames one second apart from the video, on the CPU, for a file the app already knows. Nothing is written
next to your media. Dolby Vision Profile 5 frames aren't tone-mapped, so their colours look off.

### Library Health

**Tools → Library Health** shows how many files in each library still need previews, chapter thumbnails, loudness, voice
activity or Intro & Credits. Click a number to list those files and start the matching job for them. Past 1,000 files, the
job covers the whole library.

- For Intro and Credits, the number is files nobody has looked at yet. Many shows have no intro: those are in the striped
  part of the bar.
- A preview counts when its file exists (Jellyfin: when Jellyfin says it has one). On Emby and Jellyfin, this page doesn't
  check that it was made from the current video. A preview job does, for previews this app made.
- A file a job found broken counts as **can't be read** until the file changes.
- **N from an earlier version** under Intro or Credits counts results this app made before an update that can change
  them. **Redo** reads both intros and credits again for those files in that library. The number changes at the next
  check, not when the redo ends. The nightly check never redoes them. Files where the server keeps its own marker aren't
  in this number.
- Checking only reads. **Check again** runs it, as does the [nightly check](#built-in-jobs).

Without access to Plex's database (directly or through a
[Plex database node](#plex-on-another-machine-the-plex-database-node)), only previews are counted for Plex. Jellyfin Intro
and Credits and Emby previews take longer to count, and show the last check's numbers until it finishes.

Two notices can appear here and in the bell:

- **"N previews are made but Plex isn't showing them."** **Review & fix** asks Plex to re-read those videos, one at a
  time. Thousands take hours. A re-read clears chapter thumbnails, and if those are on, a preview job adds them back.
- **"New previews only show in Plex after its maintenance window (…)"**. To see them sooner, set the Plex jobs it lists to
  "As a scheduled task and when media is added". **Setup Health** offers the change. Jobs this app does for that server
  are best set to **Never**.

### Reverse proxy

The app serves HTTP on port `8080`. A reverse proxy must forward WebSocket upgrade requests, which carry the
[live updates](reference.md#websocket-events). A proxy with its own sign-in can
[sign users in](reference.md#reverse-proxy-sign-in-auth_methodproxy) here too.

If the proxy has its own sign-in, let `/api/webhooks/` and `/api/node-link/` through without it, or give Radarr, Sonarr
and [worker nodes](remote-nodes.md) the app's direct address. Both check their own secret or key.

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

Traefik v2 and later forwards WebSocket upgrades by itself. A standard HTTP router and service is enough.

### Authentication

The web interface signs in with an access token. It is generated on first run (saved in `/config/auth.json`), set in the
setup wizard's **Security** step, or fixed by the `WEB_AUTH_TOKEN` environment variable, which overrides the wizard.

**Sign out** signs out this browser only. Changing the access token signs out every browser, except the one that changed
it in the setup wizard or by restoring a full backup. If a button says the page's security token is out of date, reload
the page.

Scripts send the token in a header on every request. A cookie from `POST /api/auth/login` doesn't work for changes:

```bash
# Bearer token
curl -H "Authorization: Bearer YOUR_TOKEN" http://localhost:8080/api/jobs

# X-Auth-Token header
curl -H "X-Auth-Token: YOUR_TOKEN" http://localhost:8080/api/jobs
```

Wrong access tokens and webhook secrets are rate limited, as are some API calls. See
[Authentication](reference.md#authentication) and [Rate limiting](reference.md#rate-limiting).

---

## Nodes<a id="remote-nodes"></a>

A node is another machine that runs part of the app's work: a **worker node** lends its GPU or CPU, and a **Plex database
node** runs beside Plex to open its database. [Use another machine's GPU](remote-nodes.md) says which you need and has the
quick setup.

### Running a worker node

[Set up a worker node](remote-nodes.md#set-up-a-worker-node) has the steps. What the command from **Add node** does, and when to change it:

- It mounts your **Media folder** at `/media`, read-only. **Add node** then looks for each library's folder there and
  fills in the mappings. Correct any it couldn't find.
- **Docker, NVIDIA** passes the GPU with `--gpus all -e NVIDIA_DRIVER_CAPABILITIES=all` (Dolby Vision tone mapping needs
  the second). **Docker, Intel or AMD** passes `--device /dev/dri:/dev/dri`. Without `/dev/dri` on the machine the
  container doesn't start ("error gathering device information").
- Over plain `http`, the node's key is sent unencrypted, and another machine that answers at the app's address can send
  the node work. Give the app a fixed address, or use `https`.
- If the app's `https` certificate is self-signed or from your own certificate authority, mount a file that has it into
  the node's container and set `REQUESTS_CA_BUNDLE` to the file's path there. On a Mac, use the app's `http` address.
- For Compose, use the file in [`nodes/worker/`](https://github.com/stevezau/media_preview_generator/blob/dev/nodes/worker/docker-compose.yml).
  Set `APP_URL` to the app's address and `NODE_CODE` to the code in the command.
- About 20 worker nodes can call one app at once. With more, its pages get slow.

### Media folders and node states

On the node's **Media** tab, each row pairs a folder this app uses with the folder the node sees the same files at.

- **Test access** checks 3 real files per library for the same size and modified time (within 2 seconds).
- The node takes no files from a library with no mapping row.
- If a library's files are links into another folder, add a row for that folder too.

Only a **Ready** node gets work. The other states on its card are **Connecting…**, **Offline**, **Key refused**, **Update
needed**, **FFmpeg missing**, **Temp folder problem**, **Access problem**, **GPU lost** (only that GPU's workers stop),
**Added twice** (one machine at two addresses) and **Paused**. Its **Setup Health** tab says what is wrong. Three
files it can't see within 10 minutes stop new work to it: the card shows **Access problem** until **Test access** passes
(the app also re-checks every 5 minutes). If a node goes away mid-file, another worker takes the file.

### Pausing a node

Click **Pause** on the node's card. It finishes the files it has, then takes no more. **Resume** gives it work again.

A worker node's card, and **This app**, has a column for each GPU and one for the CPU. While files run there, each worker
has a line: its file and how far it is, or **Free**. The icon is the job type, in the same colour as on the Dashboard.
**on CPU** marks a file that the GPU couldn't do.

Pausing a Plex database node also stops this app from reading and writing Plex's database through it. That starts at
once and lasts until you resume it. Jobs that need the database try their files again a few times. Files still left
after that wait for the next job that covers them.

### The menu bar icon on a Mac<a id="menu-bar-icon"></a>

The macOS installers add **Media Preview Node** to the menu bar, one icon for both kinds of node. It is in your home
folder's `Applications`. The icon shows waiting (a triangle), working (a triangle with a dot), paused (two bars) or
trouble (an exclamation mark).

Click it to read what the node is doing. **Show log** opens the node's log and **Restart** starts the node again.
**Quit** stops the icon and every node on this Mac until you next log in, or until you open **Media Preview Node**.

A worker node that connects to the app also has **Open the app**, and **Pause** or **Resume**, which work like the
[buttons on its card](#pausing-a-node).

To leave the icon out, add `--no-icon` to the install command.

### Moving a node to connect to the app

A worker node added by address can call the app instead. It keeps its name, mappings and worker groups.

1. Open the node's **Settings** tab and click **Let the node connect to this app**.
2. On Docker, add the `APP_URL` and `NODE_CODE` it shows to the container's environment variables and recreate the
   container. On a Mac, run the installer command it shows.

For a node that already calls the app, **New command** on the same tab makes a new code. Use it to replace the machine,
to update a Mac, or after the node lost its `/config`.

### When the app's address changes

Set `APP_URL` to the new address on each node and recreate its container. On a Mac, run
`./install-worker.sh --version X.Y.Z --app http://NEW_ADDRESS:8080` in `~/mpg-node`, where the app's command put the
installer (`X.Y.Z` is the app's version).
No new code is needed. A node added by address needs nothing.

### When a node's address changes

A node that calls the app needs nothing. For one added by address, click **Edit** on its card, change **Address** and
click **Save**.

### Updating a node

When you update the app, update every worker node to the same image tag. Until then it says **Update needed** and gets no
work. Recreate the container with the same settings and keep its `/config`: `docker compose pull && docker compose up -d`,
or `docker pull`, `docker stop media-preview-node && docker rm media-preview-node` and the same `docker run` again.
Watchtower can do this too. On a Mac, click **New command** on the node's **Settings** tab and run what it shows: every version
needs its own installer. For a Mac added by address,
[download the installer's files again](https://github.com/stevezau/media_preview_generator/blob/dev/nodes/macos/README-worker.md#update).

A Plex database node only has to be new enough, and its **Setup Health** says when it isn't. Follow the update steps for
[Linux](https://github.com/stevezau/media_preview_generator/blob/dev/nodes/plex-db/README.md),
[Windows](https://github.com/stevezau/media_preview_generator/blob/dev/nodes/windows/README.md) or
[macOS](https://github.com/stevezau/media_preview_generator/blob/dev/nodes/macos/README.md). Keep its `/config`, which
holds the loudness undo record.

### Removing a node

Click **Remove** (the bin) on the node's card. The node leaves its worker groups, and a group with no other device is removed too. If a
Plex server uses it, first choose something else under **Plex database** on that server's **Connection** tab. The node
keeps running: stop and delete its container (`docker compose down`, or `docker rm -f media-preview-node`).

A Plex database node's `/config` holds the undo record of its loudness writes (`loudness-writes.jsonl`; on Windows in
`%LOCALAPPDATA%\MediaPreviewGenerator\node`, on macOS in `~/Library/Application Support/MediaPreviewGenerator/node`).
Keep it, or [undo](plex-loudness-normalization.md#undoing-it) those writes first. On Windows remove the
node with its `uninstall.ps1`, and on macOS with its `uninstall.sh`. Both keep the record.

### Plex on another machine

[Set up a Plex database node](remote-nodes.md#set-up-a-plex-database-node) beside Plex. Plex on Windows or macOS needs one
even when the app runs in Docker Desktop on the same computer.

### One node with both roles

On the machine that runs Plex, one container can be both the worker node and the Plex database node. Start the app's
image, the same tag as the app, with `MODE=node` and both roles:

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
- [Add it by its address](remote-nodes.md#add-a-node-by-address) once and pick your Plex under **Use it for**, then use it
  in a worker group.

### A node behind a reverse proxy

This is for a node added by address. Send only this app's traffic to the node through the proxy. The node counts every
request as coming from the proxy, so after too many wrong keys it holds back everyone behind it for a while, and it
limits the connections open from one address.

If the node's https certificate is self-signed or from your own certificate authority, put a file in the app's container
with the usual public authorities plus yours (for example your host's `/etc/ssl/certs/ca-certificates.crt` with your
certificate added at the end) and set `REQUESTS_CA_BUNDLE` to its path. The file replaces the app's list for every https
connection, Plex, Emby and Jellyfin included, so keep the public authorities in it.

---

## Webhook integration

Radarr, Sonarr, or a tool such as Tdarr or a script can tell the app about a new or changed file. The app processes just
that file, after a delay that gives your media server time to add it. You need at least one server on the **Servers**
page. Work from Radarr, Sonarr or a script is published to every server that has the file. A media server's own webhook
covers only that server ([exception for Plex](multi-server.md#webhook-configuration-per-vendor)).

### Webhook secret

Webhooks authenticate with your access token by default. To use a separate **webhook secret**, open **Automation →
Triggers** and click **Generate** next to **Webhook secret**, or type one and click **Save secret**. It can't be the same
as your access token. Use it wherever these steps say token.

In Radarr and Sonarr, leave **Username** empty and put the token or secret in **Password**. A Headers section also works:
**Key** `X-Auth-Token`, **Value** the token or secret. `Authorization: Bearer` works too.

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

Add `?delay=<seconds>` (1 to 3600) to a webhook URL to override **Delay before processing** for it. Use `&delay=` if the
URL already has a `?`.

```text
http://your-server:8080/api/webhooks/radarr?delay=30
http://your-server:8080/api/webhooks/sonarr?delay=300
http://your-server:8080/api/webhooks/incoming?token=YOUR_TOKEN&delay=30
```

Keep the delay the same on every URL of one source: the latest request sets the timer.

### Custom webhook (Tdarr, scripts, etc.)

Use it when a tool such as Tdarr changes a file after Sonarr or Radarr imported it, because they send no new webhook then.
Send `POST /api/webhooks/custom` with `file_path` (one file) or `file_paths` (several):

```json
{
  "file_paths": [
    "/media/tv/Show/Season 01/S01E01.mkv",
    "/media/tv/Show/Season 01/S01E02.mkv"
  ],
  "title": "Optional display label"
}
```

`title` is the label in the jobs list. `{"eventType": "Test"}` checks the connection without processing anything.
Authenticate as in [Webhook secret](#webhook-secret). Every field is in the
[reference](reference.md#post-apiwebhookscustom).

#### Configure Tdarr

Use the **Send Web Request** Flow plugin.

1. In the app, open **Automation → Triggers** and copy the **Custom Webhook URL**.
2. In Tdarr, open your **Flow** and add **Send Web Request** after the transcode step:
   - **Method**: `POST`
   - **Request URL**: the Custom Webhook URL
   - **Request Headers**: `{"Content-Type": "application/json", "X-Auth-Token": "YOUR_TOKEN"}`
   - **Request Body**: `{"file_path": "{{{args.inputFileObj._id}}}"}`
3. Save the Flow.

> [!TIP]
> Add a **Reset Flow Error** plugin after it, so a failed request (the app is down, say) doesn't mark the transcode as
> failed.

#### Configure FileFlows

1. In FileFlows, install the **Web** plugin to get the **Web Request** node.
2. In your **Flow**, add a **Set Variable** node near the end to build the final path:
   - **Variable**: `output_file`
   - **Value**: `{folder.Orig.FullName}/{file.NameNoExtension}{ext}`
3. Add a **Web Request** node after it:
   - **Method**: `POST`
   - **URL**: the Custom Webhook URL from **Automation → Triggers**
   - **Content Type**: `JSON`
   - **Headers**: key `X-Auth-Token`, value `YOUR_TOKEN`
   - **Body**: `{"file_path": "{output_file}"}`
4. Save the flow.

#### curl example

```bash
curl -X POST "http://your-server:8080/api/webhooks/custom" \
  -H "Content-Type: application/json" \
  -H "X-Auth-Token: YOUR_TOKEN" \
  -d '{"file_path": "/media/movies/Movie (2024)/Movie.mkv"}'
```

### Webhook settings

On **Automation → Triggers**:

| Setting | Default | Description |
|---------|---------|-------------|
| **Enable webhook processing** | On | Turns webhooks on or off. |
| **Delay before processing** | 60 s | Wait before a webhook job starts (slider: 10 to 300 s). |
| **Webhook secret** | empty | See [Webhook secret](#webhook-secret). |

A file in a library you haven't selected (**Servers → Edit → Libraries**) is skipped.

### Batching and the delay

Files that arrive close together, such as a season pack, become one job for each source and server selection. Each new file restarts the delay.
The job starts at the latest 10 minutes after its first file (or after the longest delay in it, if that is longer), and
later files start a new job. **Start now** on the job skips the wait. The `/incoming` and `/server/<server_id>` URLs don't
batch this way: see [Webhook delay parameter](reference.md#webhook-delay-parameter).

If your server hasn't added the file yet, the work that needs it is [retried](#retries-and-attempts). Files with a current
preview are skipped.

---

## Auto-trigger from Plex (no Sonarr/Radarr)

For media that Sonarr, Radarr or Tdarr don't send, use the Plex webhook or the Recently added scan. Both are under
**Servers → your Plex → Edit → Webhook & Scanner**.

> [!IMPORTANT]
> Both see new library items only. When Sonarr or Radarr upgrades a file, Plex keeps the same item, so use their webhooks
> (On Upgrade) for upgrades.

### Plex webhook

It needs:

- An active Plex Pass on the server owner's account.
- **Enable mobile push notifications** on under Plex Web → Settings → General. Plex drops library events without it.

To set it up:

1. Open **Servers → your Plex → Edit → Webhook & Scanner**.
2. Check the URL. It is filled with the address you're using. Change it if Plex can't reach that address.
3. Click **Register with Plex**. It registers `/api/webhooks/server/<server_id>` with your Plex account, and you can check
   it under Plex Web → Settings → Webhooks. **Remove from Plex** unregisters it.

The job covers that Plex server only. Set up webhooks for your other servers separately.

The registered URL carries your webhook secret as `?token=…` (one is made if you have none), never your access token.
Saving a new secret updates it. Click **Re-register with Plex** if the log says an update failed, or if the app's address
changes.

### Recently added scan<a id="option-b--recently-added-scanner-universal"></a>

A schedule that looks for items Plex added recently. It needs no Plex Pass or push notifications. You can have several,
for example Movies every 15 minutes and 4K every 6 hours.

1. Open **Automation → Schedules** and click **Add schedule**.
2. Under **Files**, choose **Recently added**. Under **When**, pick how often it runs.
3. Choose a **Look back** window: 15 or 30 minutes, 1 (default), 2, 6 or 24 hours, or 3 or 7 days.
4. Pick a server and libraries (or leave all) and save.

Make the window a few times your interval, so a short outage doesn't miss items. Items that already have previews are
skipped. **Servers → Edit → Webhook & Scanner** has **Edit schedules** and **Scan all now**.

### Which option to pick

| | Plex webhook | Recently added scan |
|---|---|---|
| Delay | Instant | Up to your scan interval |
| Needs | Plex Pass and mobile push notifications | Nothing extra |
| Network | Plex must reach this app | This app must reach Plex |

You can turn on both. The scan then catches events Plex drops.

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
  short opening at the very start of the file (10 to 20 seconds) also needs the show's name on screen, IntroDB,
  TheIntroDB or the show's other episodes to confirm it. A shorter one gets no intro.

IntroDB, TheIntroDB or SkipDB alone never publish credits. An intro listed by one of them alone needs your files to confirm
it (see [season audio](#season-audio)). A marker is also left out when it can't be right: an intro that runs to the end of
the file, credits before the last quarter (unless your [window](#where-to-look-for-credits) reaches further), or an intro
starting after 35% of the file without two separate proofs.

When sources that agree contradict each other or a chapter, and neither season audio nor credit text settles it, only the
part they share is used (the latest start for credits). In that case a server that already has its own marker of that type
keeps it, and nothing is written.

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
  audio**, which never publishes on its own. A season with one episode and no earlier season gets no intro from season
  audio.
- An episode can get its intro on a later job, once other episodes have been checked. Once one
  episode has a marker, **Publish** in the [Season view](#season-view) checks the other episodes it lists again.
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
files checked without TheIntroDB are tried again by the next Intro & Credits job that includes them after it resets. A show TheIntroDB has no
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
up to 20, credits and previews up to 30. Specials, multi-episode files and episodes your server has no TheTVDB id for are
never sent.

Sending happens at the end of each Intro & Credits job, once per section: later changes aren't sent. Turning sharing on
also shares files checked earlier, when a job next includes them. The Inspector shows
what happened to each file, and Settings reads "N sent today · N waiting · N already on TheIntroDB".

#### Checking again

A database that had no entry for a file is asked again after 14 to 28 days, by the next job that includes the file. For
regular re-checks, create a schedule with **Intro & Credits** ticked under **Automation → Schedules**.

After an update that improves detection, choose **Redo them** on the card in the bell, or **Redo** under **Settings → Intro &
Credits**. **Redo** on [Library Health](#library-health) does one library. No redo changes a locked marker. See
[After an upgrade, will files be redone?](faq.md#after-an-upgrade-will-files-be-redone).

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

[Set up a Plex database node](remote-nodes.md#set-up-a-plex-database-node) has the steps: **Add node** gives you the command
to run beside Plex. The one-time database-write confirmation still applies when you turn on Intro & Credits.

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
written** means the job changed what the server shows. If a server can't be read, the file stays **Up to date** and the job
ends with a "Couldn't check what N file(s) show" warning.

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

A publish that failed is tried again after 1, 2, 4, 8 and 16 days, then by the next job that includes the file.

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
| Plex: "Plex's database was busy (held by another program) for N s…" or "Another task is still using this Plex database…" | With **Retry count** above 0, the job tries the file again after 3 minutes, up to 3 times, and then after its other files. With it at 0, the next job tries it. If it keeps happening, schedule Kometa or other tools that write to Plex's database outside your Intro & Credits jobs. |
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

HDR previews are tone-mapped to SDR (standard dynamic range) automatically. NVIDIA users should set
`NVIDIA_DRIVER_CAPABILITIES=all` (see below). More in
[HDR and Dolby Vision thumbnails](hdr-dolby-vision-thumbnails.md).

| Format | What happens |
|--------|--------------|
| HDR10, HLG, HDR10+ (without Dolby Vision) | Tone-mapped to SDR with the algorithm you choose. |
| Dolby Vision Profile 7/8 (with HDR10 fallback) | The HDR10 layer is tone-mapped. No Vulkan needed. |
| Dolby Vision whose video declares an SDR curve (such as BT.709), not Profile 5 | Processed as plain SDR, with no tone mapping. |
| Dolby Vision Profile 5 (no fallback layer) | Depends on your GPU, see below. |

### Tone-map algorithm

Set it in **Settings → Processing options → Thumbnails → HDR tone mapping**: `hable` (default), `reinhard`, `mobius`,
`clip`, `gamma` or `linear`. If HDR previews look too dark, try `reinhard`.

### Dolby Vision Profile 5

| Vendor | Notes |
|---|---|
| Intel iGPU / Arc | OpenCL tone mapping, no Vulkan needed. |
| NVIDIA | CUDA tone mapping, with Vulkan as the fallback. See the warning below. |
| AMD Radeon | Needs a hardware Vulkan driver. Untested. |
| Apple silicon (macOS worker node) | The node's GPU only. See [limits](hdr-dolby-vision-thumbnails.md#limits). |
| CPU only | No hardware Vulkan, so previews come out with a green and purple tint. |

> [!IMPORTANT]
> NVIDIA users: set `NVIDIA_DRIVER_CAPABILITIES=all` (or include `graphics`).
>
> Without `graphics`, NVIDIA's Vulkan driver isn't loaded. A Profile 5 file that CUDA tone mapping fails on, or any
> Profile 5 file on an FFmpeg without CUDA tone mapping, gets a green and purple tint.
>
> To fix it, add `-e NVIDIA_DRIVER_CAPABILITIES=all` to your `docker run` command (or the `environment:` block of your
> compose file) and restart the container. `compute,video,utility,graphics` also works.
>
> If the banner says none of NVIDIA's graphics driver files are in the container, see
> [NVIDIA graphics files missing from the container](hdr-dolby-vision-thumbnails.md#nvidia-graphics-files-missing-from-the-container).

---

## Troubleshooting

| Symptom | Likely cause | Fix |
|---------|--------------|-----|
| Job **Failed** (red): "N of M item(s) weren't found on disk. See each file's reason in the Files panel." | Files deleted or renamed since the server scanned, a wrong path mapping, or a disk that isn't mounted. | Open the Files panel for each file's reason. Check the disk is mounted and the server's [Path mappings](reference.md#path-mappings). Each server has its own list. |
| Job **Completed with warnings** (amber): "N file(s) partly failed" | One server got the result and another failed. | The Files panel lists them as **Partly failed**. Open a file to see which server failed and why. |
| Job **Completed with warnings** (amber): "N file(s) weren't found on disk" | Some files are missing, usually deleted or renamed since the server last scanned. | The Files panel lists them as **Not found**. If they should exist, check the disk is mounted. |
| `GPU permission denied` | The container user can't access the GPU device files. | Set `PUID` and `PGID` to a user with GPU access. On Unraid use `PUID=99` and `PGID=100`. |
| Files fail with "The Plex config folder has no Media/localhost folder", or a write to it is refused | The mount is wrong or read-only, or the Plex config folder on the **Servers** page doesn't match it. | Check the mounted `/plex` path contains `Cache`, `Media` and `Metadata` (`ls -la "/path/to/Library/Application Support/Plex Media Server"`). Setup Health shows this per Plex server. |
| Files fail with "isn't Jellyfin's config folder, or it isn't mounted" | Off-media trickplay is on and Jellyfin's config folder isn't mounted at the path on the server's **Connection** tab. | Mount Jellyfin's config folder read-write and check the path. |
| `Connection failed` on a server card | Wrong URL, unreachable host, or wrong token. | Use the server's IP address (not `localhost` in Docker), check the server is running, and test the URL and token with curl. |
| Job waits for workers | No compatible enabled group, outside group hours, unavailable GPU, or busy workers. | Read the waiting reason. In **Settings → Workers**, check job permissions, hours and hardware. Loudness and voice activity need a CPU device. |
| Notification **Can't read a media folder** | A share or disk is offline, wasn't mounted when the container started, or has hung for 30 seconds or more. Or a volume mount or [path mapping](reference.md#path-mappings) is wrong. | The card names each folder and what to check. It goes away once the folder can be read. |
| Notification **Worker groups switched off** | A worker group in `settings.json` has a value this app can't use. | The card names the group and the problem. Add the group again under **Settings → Workers**. |
| Job shows **Waiting to start** | Three other jobs are listing their files. | It starts when one finishes listing. High-priority jobs go first. Also check for Pause or a job pause. |
| Job shows **Waiting for a free worker** | Every worker for this job type is busy, or the job is paused. | Wait, add workers or turn on a worker group for this job type under **Settings → Workers**, or **Resume** the job. |
| Webhook returns `401` | The token is wrong or missing. | In Sonarr or Radarr, leave **Username** empty and put your access token or webhook secret in **Password**. |
| Webhook test passes but imports don't create jobs | Wrong events, or webhook processing is off. | Turn on **On Import** (Radarr) or **On File Import** (Sonarr), and check **Enable webhook processing** is on (**Automation → Triggers**). |
| Log warns `Webhook from sonarr: ignored '…': the payload didn't carry a file path` | The payload has no `episodeFile`, `episodeFiles[]` or `filePath`. | Send Sonarr's standard webhook body. A custom template or proxy must keep `episodeFile.path` (or `series.path` plus `episodeFile.relativePath`). |
| New files are imported but previews aren't generated | The server hasn't indexed the file, or the path mapping is wrong. | Raise **Delay before processing**. Check the file's library is selected (**Servers → Edit → Libraries**) and its path mapping. |
| Job warning: "N file(s) still need attention after N retries, so no more retries are queued. The next scheduled scan will pick them up." | The server hadn't added the file to its library by the last retry. | A scheduled scan picks it up later. Otherwise raise **Retry count** or **Initial retry delay** (**Settings → Processing options → Retry policy**), or check the file is under a library folder the server scans. |
| Radarr or Sonarr can't reach the webhook URL | Network or hostname issue. | Use the host IP or a reachable Docker hostname (not `localhost`), then check the firewall and port `8080`. |
| New jobs start after I paused | **Pause** wasn't used, or the page hasn't refreshed. | Use **Pause** in the **Workers** header. It is saved and stops files in progress. Reducing a worker group or closing worker hours lets current files finish. |
| Dolby Vision Profile 5 previews have a green and purple tint, and the log warns that no working Vulkan device was found | The container can't reach a hardware Vulkan device. | Intel or AMD: add `--device /dev/dri:/dev/dri`. NVIDIA: set `NVIDIA_DRIVER_CAPABILITIES=all`, and if still tinted, start with `--runtime=nvidia`. |

### Debug logging

For a persistent problem, set **Settings → Logging → Log level** to `DEBUG`. It applies at once. The `LOG_LEVEL`
environment variable is read once, on first start.

---

## Back up and restore

**Settings → Backups → Full backup** has two buttons.

- **Download backup** saves one zip of your settings, schedules, webhook history, access token and Intro & Credits
  data. Job history, logs and caches aren't in it.
- **Restore from backup** puts the files from such a zip back. Your current files are backed up first, so you can undo
  it from the **Backups** list on the Settings page. Restart the container to finish: the Intro & Credits data goes back
  in when it starts.

The zip holds your server tokens, access token and webhook secret. Store it where only you can read it. After a restore,
you, your scripts and your webhooks need the access token from the backup, unless `WEB_AUTH_TOKEN` is set.

To restore on a new install, finish the setup wizard first, then restore over it.

## Rolling back to a previous version

Going back to an older version is manual. A version refuses to start against settings saved by a newer one, so you
don't lose data. To revert from a release that changed the settings format:

1. Stop the container.
   ```bash
   docker stop media-preview-generator
   ```
2. Restore the backups in your config volume. Before an upgrade changes the settings format, the app copies
   `settings.json` to `settings.json.pre-v<N>.bak`, where `<N>` is the settings format number you upgraded from. The
   **Settings migrated** notice names that copy. Before each save, the app also copies the JSON file it is about to
   change to `<file>.<timestamp>.bak`, for example `settings.json.20261002-071500.bak` (UTC).
   ```bash
   cd /your/config/dir
   ls settings.json.*.bak                                # find the one from before the upgrade
   cp settings.json.pre-v<N>.bak settings.json           # required
   cp schedules.json.<timestamp>.bak schedules.json      # if you use Schedules
   ```
   Only the newest 10 timestamped backups of each file are kept by default (**Settings → Backups**), so copy the
   `schedules.json` one from before the upgrade somewhere safe if you may roll back later. The `pre-v<N>` copy is never
   deleted. `jobs.db` has no backup. To recover an older job database, restore your full config-volume snapshot.
3. Start the older app version that wrote those files.
   ```bash
   docker run ... your/image:older-tag
   ```

> [!WARNING]
> **Rolling back to a version from before Intro & Credits existed.** The older version runs a leftover Intro & Credits
> job as a full preview scan of that job's libraries. Before you stop the container, cancel every pending or running
> Intro & Credits job on the Dashboard. This doesn't restore markers already written to Plex, Jellyfin or Emby, and the
> older version can't write or read them.
>
> It also runs each Intro & Credits schedule as a full preview scan on every tick. While the newer version is still
> running, open **Automation → Schedules** and delete (or disable) every schedule with the **Intro & Credits** badge.
> Editing `schedules.json` by hand isn't enough, because the older version also starts the jobs stored in
> `scheduler.db`. Then keep the current `schedules.json`: in step 2, don't restore a `schedules.json` backup from before
> that change, or the schedules come back.
>
> An older version can't open the Intro & Credits database after it was upgraded and logs "markers.db was created by a
> newer version". Your settings and previews are unaffected. Before upgrading it, the app copies it once to
> `markers.db.pre-v4.bak` in `/config`. To roll back, stop the container and put that copy back as `markers.db`. What
> Intro & Credits stored since the upgrade is lost.

> **Multi-server installs.** A multi-server install can't go back to a single-server release without losing the second
> and third servers' settings. The older release refuses to start against a newer `settings.json`, and its log message
> says where the backups are.

---

## Support

Open a [GitHub issue](https://github.com/stevezau/media_preview_generator/issues).

---

[Back to Docs](README.md) | [Main README](https://github.com/stevezau/media_preview_generator/blob/dev/README.md)
