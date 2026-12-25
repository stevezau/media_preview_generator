---
title: Getting Started
heading: Getting Started
description: Install Media Preview Generator with Docker or Docker Compose, then set up GPU access, volume mounts and networking.
---

<section class="setup-path" aria-labelledby="setup-path-title">
  <div class="setup-path__head">
    <h2 id="setup-path-title">Pick your setup</h2>
    <p>Pick your host, GPU and server to jump to the matching steps.</p>
  </div>
  <div class="setup-path__choices">
    <label>Container host
      <select id="setup-host">
        <option value="linux">Linux</option>
        <option value="unraid">Unraid</option>
        <option value="windows">Windows with Docker Desktop</option>
        <option value="macos">macOS</option>
      </select>
    </label>
    <label>Processing hardware
      <select id="setup-gpu">
        <option value="intel">Intel GPU</option>
        <option value="amd">AMD GPU</option>
        <option value="nvidia">NVIDIA GPU</option>
        <option value="cpu">CPU only</option>
      </select>
    </label>
    <label>Media server output
      <select id="setup-server">
        <option value="plex">Plex</option>
        <option value="emby">Emby</option>
        <option value="jellyfin">Jellyfin</option>
      </select>
    </label>
  </div>
  <div class="setup-path__result" id="setup-path-result" aria-live="polite"></div>
  <ol class="setup-path__steps" aria-label="First-run sequence">
    <li>Check prerequisites</li>
    <li>Run the container</li>
    <li>Get the access token</li>
    <li>Complete the setup wizard</li>
    <li>Check server settings</li>
    <li>Add webhooks or a schedule</li>
  </ol>
</section>

<nav class="breadcrumbs" aria-label="Breadcrumb"><a href="README.md">Docs</a> <span aria-hidden="true">/</span> Getting Started</nav>

Install the app with Docker, connect your servers and choose your GPU. For jobs and troubleshooting, see [Guides & Troubleshooting](guides.md). For every setting and API endpoint, see the [Configuration & API Reference](reference.md).

<details class="page-toc" id="contents">
<summary>On this page</summary>
<div markdown="1">

- [Prerequisites](#prerequisites)
- [Volume mounts](#volume-mounts)
- [Quick start (Docker)](#quick-start-docker)
- [Recommended media-server settings](#recommended-media-server-settings)
- [Access token](#authentication-token)
- [Docker Compose](#docker-compose)
- [GPU acceleration](#gpu-acceleration)
- [Unraid](#unraid)
- [Networking](#networking)
- [Common operations](#common-operations)

</div>
</details>

---

## Prerequisites

1. Docker on the machine that will run the app. The app runs only in Docker and is used through its web UI. There is no command line.
2. A Plex, Emby or Jellyfin server this container can reach over the network. You can add more than one, in any mix.

---

## Volume mounts

The container reads your media, and writes previews to the places below.

| Container path | Holds | Mode | Needed |
|----------------|-------|------|--------|
| `/media` | Your media files. FFmpeg reads the videos here. | `ro` for Plex. `rw` for Emby, and for Jellyfin in its default layout. | Always |
| `/plex` | Plex's config folder, where Plex keeps its previews | `rw` | When you add a Plex server |
| `/config` | This app's settings, schedules and job history | `rw` | Always |

Which servers need the media mounted `:rw`:

- **Plex:** no. Previews go into `/plex`.
- **Emby:** yes. The preview file is written next to each video (for example `<video>-320-10.bif`).
- **Jellyfin, default layout:** yes. Previews are written next to each video (`<video>.trickplay/`).
- **Jellyfin, off-media mode:** no. Previews go into Jellyfin's config folder instead, which needs the Media Preview Bridge plugin and Jellyfin's config folder mounted read-write here. See [off-media mode](guides/previews-readiness.md#jellyfin-config-folder).

With a `:ro` media mount, Emby and default-layout Jellyfin can't save anything. Each file fails for that server with "Could not write preview file: … Read-only file system" in the job's per-server result and in the logs. These files are not retried, so fix the mount and run the job again with **Missing only**. Other servers that have the same file are not affected. No setup check warns about this in advance. A Jellyfin-only or Emby-only setup doesn't need `/plex`.

---

## Quick start (Docker)

### Step 1: Run the container

```bash
docker run -d \
  --name media-preview-generator \
  --restart unless-stopped \
  -p 8080:8080 \
  -e PUID=1000 \
  -e PGID=1000 \
  -v /path/to/media:/media:ro \
  -v /path/to/plex/config:/plex:rw \
  -v /path/to/app/config:/config:rw \
  stevezzau/media_preview_generator:latest
```

Replace the three paths with your own. For Emby or Jellyfin, change the media mount to `:rw`. Leave out the `/plex` line if you have no Plex server. No environment variables are needed. Servers, libraries, workers and path mappings are set up in the wizard, **Servers** and **Settings**. Environment variables you can set are in the [reference](reference.md).

On Linux, also add:

- `-v /etc/localtime:/etc/localtime:ro`, so logs and schedules use your local time. If your host has no `/etc/localtime` (some NAS devices), use `-e TZ=America/New_York` with your [timezone](https://en.wikipedia.org/wiki/List_of_tz_database_time_zones) instead.
- `--device /dev/dri:/dev/dri` to use an Intel or AMD GPU. Other GPUs are in [GPU acceleration](#gpu-acceleration).

### Step 2: Get your access token

On first start the app creates a random access token and saves it in `auth.json` in the folder you mounted as `/config`. The logs show only its last 4 characters, so read it from the file:

```bash
docker exec media-preview-generator cat /config/auth.json
```

To choose your own token instead, set `WEB_AUTH_TOKEN` on the container. See [Access token](#authentication-token).

### Step 3: Complete the setup wizard

1. Open `http://YOUR_SERVER_IP:8080` and enter the access token.
2. Follow the wizard. Its steps are **Server type**, **Connect**, **Paths**, **Options** and **Security**:
   - **Server type:** click **Plex**, **Emby** or **Jellyfin**.
     - **Plex:** click **Sign in with Plex**, then **Next**. If plex.tv is blocked, open **Can't reach plex.tv? Enter server details manually**, enter the URL and token, and click **Test connection**.
     - **Emby:** enter the server URL, then choose **Username and password** or **API key**. Click **Test connection**, then **Save server**.
     - **Jellyfin:** enter the server URL, then choose **Quick Connect**, **Username and password** or **API key**. For Quick Connect, a Jellyfin admin must first turn it on under **Server → Quick Connect** in Jellyfin. Click **Start Quick Connect** and enter the code it shows in your Jellyfin profile menu. Then click **Test connection** and **Save server**.
     - **Skip for now** ends the wizard and takes you to **Servers**, where you can add servers later.
   - **Connect** (Plex only): pick the Plex server, then tick the libraries to monitor. For Emby and Jellyfin, choose libraries later in **Servers → Edit → Libraries**.
   - **Paths:** for Plex, confirm the Plex config folder (usually `/plex` in this container). **Check a real file** confirms this container can read a media file at the path your server reports. Under **Advanced**, add path mappings and excluded paths if you need them.
   - **Options:** **GPU device tuning** lists detected GPUs (**Rescan GPUs** detects them again). Below it, set up your worker groups, then the preview interval and quality under **Thumbnails**. These apply to every server.
   - **Security:** choose a new access token (at least 8 characters, different from the current one) and click **Finish setup**. If you already chose one, you can leave both fields blank to keep it. If `WEB_AUTH_TOKEN` is set, the token is fixed and this step says so.

Add more servers at any time with **Servers → Add server**. Change a server's connection, libraries and paths under **Servers**, and everything else under **Settings**.

---

## Recommended media-server settings

Each server reads previews in its own format: Plex a BIF bundle in its config folder, Emby a BIF file next to the video, and Jellyfin trickplay images. The app writes the right one for each.

Turn off each server's own preview generation, so it doesn't repeat the work on its CPU:

- **Plex:** **Settings → Library → Generate video preview thumbnails → Never**.
- **Emby:** turn off its scan-time thumbnail extraction and chapter-image extraction on each library. The **Setup Health** tab recommends this and turns them off when you click **Disable**. The app never changes them on its own.
- **Jellyfin:** keep **Enable trickplay image extraction** on for each library. Jellyfin reads this app's previews only when it is on. For **Extract trickplay images during the library scan**, turn it off if the Media Preview Bridge plugin is installed. Without the plugin, keep it on. Otherwise new previews wait for Jellyfin's daily trickplay task (3 AM by default).

The **Setup Health** tab (**Servers → Edit**) checks all of these and can change them for you. See [Setup Health](guides/previews-readiness.md).

Next, add [Sonarr and Radarr webhooks](guides.md#webhook-integration) to process new imports, and a daily schedule such as `0 2 * * *` on the **Automation** page to catch anything the webhooks miss.

---

## Access token<a id="authentication-token"></a>

The access token signs you in to this app. Read it with the command in [Step 2](#step-2-get-your-access-token). Set `WEB_AUTH_TOKEN=your-token` on the container to fix the token yourself.

---

## Docker Compose

[docker-compose.example.yml](https://github.com/stevezau/media_preview_generator/blob/dev/docker-compose.example.yml) has three configurations:

| Configuration | Use |
|---------------|-----|
| **GPU** | One service for Intel, AMD and NVIDIA, with comments |
| **CPU-Only** | A minimal service. Turn off all GPUs in Settings after the first run. |
| **Unraid** | Intel iGPU by default, with an NVIDIA alternative and Unraid paths |

Copy the file, uncomment the section for your hardware and adjust the volume paths.

> [!WARNING]
> Don't set `init: true`. The container will not start.

---

## GPU acceleration

To use a GPU in another machine, add it as a [worker node](remote-nodes.md). To see what the app detected, open **Settings → Processing options → GPU device tuning**. It lists each GPU with its device ID, name and type. The wizard shows the same list in its **Options** step.

### Supported GPUs

| GPU | Platform | Acceleration | Docker needs |
|-----|----------|--------------|--------------|
| **NVIDIA** | Linux | CUDA/NVENC | NVIDIA Container Toolkit |
| **AMD** | Linux | VAAPI | Device passthrough |
| **Intel** | Linux | VAAPI/QuickSync | Device passthrough |
| **NVIDIA** | Windows | CUDA/NVENC | Docker Desktop (WSL2 backend) and `--gpus all` |
| **AMD/Intel** | Windows | None | CPU only |
| **Apple Silicon / Intel** | macOS | None in Docker | CPU only. A Mac with Apple silicon can use its GPU as a native [worker node](remote-nodes.md) |

### Intel iGPU (QuickSync)

Add the device to the Step 1 command:

```bash
  --device /dev/dri:/dev/dri
```

Check that the device exists on the host:

```bash
ls -la /dev/dri
# Should show: card0, renderD128
```

The container finds the GPU's device groups at startup and adds its user to them. If you still see permission errors, pass the whole `/dev/dri` directory:

```bash
# Correct
--device /dev/dri:/dev/dri

# Wrong: a single device can stop other devices being found
--device /dev/dri/renderD128:/dev/dri/renderD128
```

To find the device's group on the host:

```bash
stat -c '%g' /dev/dri/renderD128
# Common groups: 'video' (44), 'render' (105), depending on the distro
```

### NVIDIA GPU

On Linux, install the NVIDIA drivers and the [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/install-guide.html). On Windows, skip the toolkit. See [Windows](#windows).

Add these to the Step 1 command:

```bash
  --gpus all \
  -e NVIDIA_VISIBLE_DEVICES=all \
  -e NVIDIA_DRIVER_CAPABILITIES=all \
```

Use `all` for `NVIDIA_DRIVER_CAPABILITIES`. NVIDIA's default leaves out video decoding, and the Vulkan driver that Dolby Vision Profile 5 falls back on. See [HDR and Dolby Vision](hdr-dolby-vision-thumbnails.md#nvidia-and-dolby-vision-profile-5).

Use `--gpus all` or the NVIDIA runtime (`runtime: nvidia` in Compose). Passing `/dev/nvidia*` as devices gives the container the GPU but not the driver, so the GPU isn't detected and the log warns that the NVIDIA driver isn't in the container.

With two or more NVIDIA cards, each card appears as its own row in **Settings → Processing options → GPU device tuning**. Choose which card each worker group uses in **Settings → Workers**.

In Docker Compose:

```yaml
services:
  media-preview-generator:
    image: stevezzau/media_preview_generator:latest
    environment:
      - NVIDIA_VISIBLE_DEVICES=all
      - NVIDIA_DRIVER_CAPABILITIES=all
    deploy:
      resources:
        reservations:
          devices:
            - driver: nvidia
              count: all
              capabilities: [gpu]
```

### AMD GPU

Use the same device line as Intel:

```bash
  --device /dev/dri:/dev/dri
```

The host needs its VAAPI drivers (Mesa). The container finds the GPU's device groups at startup.

### Windows

**NVIDIA** works under Docker. You need:

1. Docker Desktop with the **WSL2 backend** (**Settings → General → Use the WSL 2 based engine**). The Hyper-V backend has no GPU support.
2. A current NVIDIA Windows driver with WSL2 GPU support.
3. An up-to-date WSL2 kernel. Run `wsl --update`.

Then use the Step 1 command with `--gpus all`, as in [NVIDIA GPU](#nvidia-gpu). Don't add `--device /dev/dri:/dev/dri` on Windows. Under WSL2 it isn't a real GPU. Check **Settings → Processing options → GPU device tuning**: your card should be listed with CUDA acceleration. WSL2 GPU detection is less reliable than on a Linux host. If GPU jobs misbehave, run the container on a Linux host. Dolby Vision Profile 5 is tone-mapped with CUDA there ([NVIDIA on Windows](hdr-dolby-vision-thumbnails.md#nvidia-on-windows-wsl2)).

**AMD and Intel** GPUs are not used under Docker on Windows, so processing runs on the CPU. Add CPU workers in **Settings → Workers**, or run a [worker node](remote-nodes.md) on a Linux machine with the GPU.

**Plex installed on Windows (not in Docker):** previews work as they are. For Intro & Credits, chapter thumbnails, loudness, voice activity and the full Library Health counts, which read Plex's database that Docker Desktop can't open safely from a Windows folder, run a [Plex database node for Windows](https://github.com/stevezau/media_preview_generator/blob/dev/nodes/windows/README.md) beside Plex and add it as `http://host.docker.internal:9494`. See [Plex database node](remote-nodes.md#set-up-a-plex-database-node).

### macOS

Docker Desktop on macOS can't use the GPU, on Apple Silicon or Intel, so processing runs on the CPU. Add CPU workers in **Settings → Workers**, or run the container on a Linux host to use a GPU. To use the GPU of a Mac with Apple silicon, install a [worker node](remote-nodes.md) on it natively. Apple Silicon Macs run the native ARM64 image, which is faster than an emulated x86 image.

**Plex installed on the Mac (not in Docker):** previews work as they are. For Intro & Credits, chapter thumbnails, loudness, voice activity and the full Library Health counts, which read Plex's database that Docker Desktop can't open safely from a Mac folder, run a [Plex database node for macOS](https://github.com/stevezau/media_preview_generator/blob/dev/nodes/macos/README.md) beside Plex and add it as `http://host.docker.internal:9494`. It needs a Mac with Apple silicon. See [Plex database node](remote-nodes.md#set-up-a-plex-database-node).

### Worker configuration

A **worker** is one slot that processes one file at a time. More workers process more files at once and load the CPU or GPU more.

Set up workers in **worker groups** under **Settings → Workers**. Each group has a name, when it is available (always, or on a weekly schedule) and its devices. Each device is the CPU or a GPU, with a worker count from 1 to 64 and the job types it runs (previews and Intro & Credits, and on the CPU also loudness and voice activity). For CPU-only, use CPU devices only.

**Settings → Processing options → GPU device tuning** sets **FFmpeg threads per worker** for each GPU: how many CPU threads each GPU worker may use. The default is 2, and 0 means no cap.

Start with a few workers and raise the count while you watch system load. Devices on [worker nodes](remote-nodes.md) appear here too. The Dashboard's Workers panel shows each group's and device's activity. **Manage groups** opens the group settings.

---

## Unraid

Install the template from **Community Applications** (search for `media-preview-generator`), or use the `docker run` command below. The template's main fields are **Media Path** (`/media`), **Plex Config Folder** (`/plex`), **Config Path** (`/config`), **PUID** (`99`) and **PGID** (`100`). Then open `http://YOUR_UNRAID_IP:8080`, sign in with the token from `auth.json` in the app's config folder (or set `WEB_AUTH_TOKEN`), and complete the [setup wizard](#step-3-complete-the-setup-wizard).

### Manual docker run (Intel iGPU)

```bash
docker run -d \
  --name media-preview-generator \
  --restart unless-stopped \
  -p 8080:8080 \
  -l net.unraid.docker.webui="http://[IP]:[PORT:8080]/" \
  --device /dev/dri:/dev/dri \
  -e WEB_AUTH_TOKEN=my-secret-token \
  -e PUID=99 \
  -e PGID=100 \
  -v /mnt/user/data/plex:/data/plex:ro \
  -v "/mnt/cache/appdata/plex/Library/Application Support/Plex Media Server":/plex:rw \
  -v /mnt/user/appdata/media-preview-generator:/config:rw \
  -v /etc/localtime:/etc/localtime:ro \
  stevezzau/media_preview_generator:latest
```

- `-l net.unraid.docker.webui` adds a Web UI button in Unraid.
- `WEB_AUTH_TOKEN` is your access token. Set your own.
- `PUID=99` and `PGID=100` are Unraid's `nobody:users` account.
- `/data/plex` is the same path Plex uses for media, so no path mapping is needed.
- For Emby, or Jellyfin in its default layout, change `:ro` on the media mount to `:rw`.

**NVIDIA:** install the Nvidia-Driver plugin from Community Applications. Replace `--device /dev/dri:/dev/dri` with `--runtime=nvidia`, and add `-e NVIDIA_VISIBLE_DEVICES=all` and `-e NVIDIA_DRIVER_CAPABILITIES=all`. Use `--runtime=nvidia`, not `--gpus all`. If you see `docker: Error response from daemon: AMD CDI spec not found`, you used `--gpus all`.

**Custom network with a fixed IP (br0, br1):** add `--network=br0 --ip=192.168.1.50` and leave out `-p 8080:8080`. The web UI is then at `http://192.168.1.50:8080`.

If previews fail to save into the Plex config folder, make it writable for PUID 99 and PGID 100:

```bash
chown -R 99:100 "/mnt/cache/appdata/plex/Library/Application Support/Plex Media Server/Media/"
chmod -R 775 "/mnt/cache/appdata/plex/Library/Application Support/Plex Media Server/Media/"
```

### Path mapping for Plex

You need a path mapping only when this container mounts media at a different path from Plex. Mounting media at the same container path as Plex needs none:

```
Plex:           /mnt/user/data/plex → /data/plex
This container: /mnt/user/data/plex → /data/plex
```

If you mount it at `/media` instead:

```
Plex:           /mnt/user/data/plex → /data/plex
This container: /mnt/user/data/plex → /media
```

Add the mapping in the wizard (**Paths**, **Advanced**) or later in **Servers → Edit → Path mappings**:

- **Path on the server:** `/data/plex`
- **Path in this app:** `/media`

See [Path mappings](reference.md#path-mappings) for more examples.

If you follow the TRaSH Guides, give the Plex container a second path (container path `/server/media/plex/`, host path `/mnt/user/media/plex/`), then point each Plex library at `/server/media/plex/<media-folder>`, for example `/server/media/plex/tv`. Mount the same host path in this container at the same container path and no mapping is needed.

---

## Networking

> [!IMPORTANT]
> Use a routable IP address for your media servers, not `localhost`. The container can't reach `localhost` on your Docker host. If you enter a server URL by hand, use something like `http://192.168.1.100:32400` (Plex) or `http://192.168.1.100:8096` (Emby or Jellyfin). The wizard picks routable URLs for you when it can.

```
Where is the media server?
│
├── Same Docker host as this app?
│   ├── Server uses host network      → Use --network host
│   ├── Server uses bridge (default)  → Use the same network, or the server's IP and port
│   └── Server uses custom (br1, macvlan) → Use the same custom network
│
└── Different machine?
    └── Use a bridge network with the server's IP address
```

This applies to Plex (port 32400), Emby (port 8096) and Jellyfin (port 8096). With several servers, make sure the container can reach each one. The Servers page shows a red status dot on any server card the app can't reach.

If Plex runs on another machine and you want Intro & Credits, chapter thumbnails, loudness or voice activity, run a [Plex database node](remote-nodes.md) beside it.

---

## Common operations

### View logs

```bash
docker logs media-preview-generator          # All logs
docker logs -f media-preview-generator       # Follow logs
```

### Update

```bash
docker pull stevezzau/media_preview_generator:latest
docker stop media-preview-generator
docker rm media-preview-generator
# Re-run your docker run command
```

The `/config` folder is kept, so server connections, worker groups and schedules come back when you re-run the container.

### Image tags

| Tag | Source | Use for |
|---|---|---|
| `:latest` | The latest GitHub release | Most people |
| `:5.x.y` | One specific release | Pinning a version |
| `:dev` | Every push to `dev` | Testing new changes. May break. |

See the [releases page](https://github.com/stevezau/media_preview_generator/releases) for versions and release notes. The web UI's version banner compares `:latest` and pinned tags with the latest release, and `:dev` with the newest `dev` commit.

---

## Related docs

- [Web interface guide](guides.md#web-interface)
- [Webhook integration](guides.md#webhook-integration)
- [Guides & Troubleshooting](guides.md)
- [Configuration & API Reference](reference.md)
- [FAQ](faq.md)
- [Contributing & Development](https://github.com/stevezau/media_preview_generator/blob/dev/CONTRIBUTING.md)

---

[Back to Docs](README.md) | [Main README](https://github.com/stevezau/media_preview_generator/blob/dev/README.md)
