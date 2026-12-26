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

The version you're running is under the app's name in the top bar. A dot beside it means a newer version is out. Click
the version for the release notes. The **Tools** menu holds the **Inspector**, **Library Health**, **Logs** and
**Webhook activity**.

### Dashboard

Jobs have a priority: **High**, **Normal** or **Low**. Change a waiting job's priority from the **Priority** menu in its
row. Priority decides who gets the next free worker, file by file: a High job overtakes a running full scan without
cancelling it, and the scan gets no new files until the High job is done. Jobs of the same priority take turns.

At most 3 jobs start up (load settings and list files) at a time. The others show **Waiting to start**, highest priority
and then oldest first. A job that no open worker group can run waits without holding up other jobs. A schedule that comes
due while its previous job is unfinished reuses that job.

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
cancel or delete several at once. Cancelling a job that is waiting to retry cancels its retries.

**View logs** opens **Job details**, with the log and a **Files** tab showing what happened to each file.

### Pause and resume

| Control | What it does |
|---|---|
| **Pause** in the **Workers** header | Stops all processing. No new jobs start (manual, scheduled or webhook), and files already running stop where they are and carry on when you resume. It survives restarts. |
| **Resume** in the **Workers** header | Clears your manual pause. A [pause schedule](#pause-schedule) window can still hold processing until it ends. |
| **Pause** / **Resume** on a job row | Pauses that job only, whatever its type. Its running files finish and no new ones start. A schedule's stop time or **Pause** in the Workers header still stops running files where they are. |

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
**CPU fallback**.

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
   the same files at, click **Test access**, then **Save**. You can change these later on the node's **Media** tab.
   - **Test access** checks 3 real files per library for the same size and modified time (within 2 seconds).
   - The node takes no files from a library with no mapping row.
   - If a library's files are links into another folder, add a row for that folder too.
3. In **Settings → Workers**, add the node's GPU or CPU to a worker group.

Only a **Ready** node gets work. The other states on its card are **Connecting…**, **Offline**, **Key refused**, **Update
needed**, **FFmpeg missing**, **Temp folder problem**, **Access problem**, **GPU lost** (only that GPU's workers stop),
**Added twice** (one machine at two addresses) and **Turned off**. Its **Setup Health** tab says what is wrong. Three
files it can't see within 10 minutes pause it with **Access problem** until **Test access** passes (the app also re-checks
every 5 minutes). If a node goes away mid-file, another worker takes the file.

### Updating a node

When you update the app, update every worker node to the same image tag. Until then it says **Update needed** and gets no
work. Recreate the container with the same settings and keep its `/config`: `docker compose pull && docker compose up -d`,
or `docker pull`, `docker stop media-preview-node && docker rm media-preview-node` and the same `docker run` again.
Watchtower can do this too.

A Plex database node only has to be new enough, and its **Setup Health** says when it isn't. Follow the update steps for
[Linux](https://github.com/stevezau/media_preview_generator/blob/dev/nodes/plex-db/README.md),
[Windows](https://github.com/stevezau/media_preview_generator/blob/dev/nodes/windows/README.md) or
[macOS](https://github.com/stevezau/media_preview_generator/blob/dev/nodes/macos/README.md). Keep its `/config`, which
holds the loudness undo record.

### Removing a node

Open the node and click **Remove** on its **Settings** tab. First take it out of any worker group or Plex server that uses
it. The node keeps running: stop and delete its container (`docker compose down`, or `docker rm -f media-preview-node`).

A Plex database node's `/config` holds the undo record of its loudness writes (`loudness-writes.jsonl`; on Windows in
`%LOCALAPPDATA%\MediaPreviewGenerator\node`, on macOS in `~/Library/Application Support/MediaPreviewGenerator/node`).
Keep it, or [undo](plex-loudness-normalization.md#undoing-it) those writes first. The Windows `uninstall.ps1` and macOS
`uninstall.sh` keep the record.

### Plex on another machine

Run a [Plex database node](remote-nodes.md#set-up-a-plex-database-node) beside Plex, add it under **Settings → Nodes**,
then pick it in **Servers → your Plex → Edit → Connection → Plex database**. Plex on Windows or macOS needs one even when
the app runs in Docker Desktop on the same computer.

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

Send only this app's traffic to the node through the proxy. The node counts every request as coming from the proxy, so
after too many wrong keys it holds back everyone behind it for a while, and it limits the connections open from one
address.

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
