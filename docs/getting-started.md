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
    <li>Choose an access token</li>
    <li>Complete the setup wizard</li>
    <li>Check server settings</li>
    <li>Add webhooks or a schedule</li>
  </ol>
</section>

<nav class="breadcrumbs" aria-label="Breadcrumb"><a href="README.md">Docs</a> <span aria-hidden="true">/</span> Getting Started</nav>

Install the app with Docker, connect your servers and choose your GPU.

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

| Container path | Holds | Mode | Needed |
|----------------|-------|------|--------|
| `/media` | Your media files | `ro` for Plex. `rw` for Emby, and for Jellyfin in its default layout. | Always |
| `/plex` | Plex's config folder, where Plex keeps its previews | `rw` | When you add a Plex server |
| `/config` | This app's settings, schedules and job history | `rw` | Always |

Emby and default-layout Jellyfin previews are written next to each video, so those need `/media` as `rw`. With `ro`, each file fails for that server with "Could not write preview file: … Read-only file system". Other servers that have the same file still get their previews. These files are not retried: fix the mount and run the job again with **Missing only**. The setup wizard warns you about a read-only mount.

To keep Jellyfin's media read-only, use [off-media mode](guides/previews-readiness.md#jellyfin-config-folder). It needs the Media Preview Bridge plugin and Jellyfin's config folder mounted read-write here.

---

## Quick start (Docker)

### Step 1: Run the container

```bash
docker run -d \
  --name media-preview-generator \
  --restart unless-stopped \
  -p 8080:8080 \
  --device /dev/dri:/dev/dri \
  -e PUID=1000 \
  -e PGID=1000 \
  -v /path/to/media:/media:rw \
  -v /path/to/plex/config:/plex:rw \
  -v /path/to/app/config:/config:rw \
  stevezzau/media_preview_generator:latest
```

Replace the three paths with your own, then change what doesn't fit your machine:

- `--device /dev/dri:/dev/dri` is for an Intel or AMD GPU on Linux. Delete the line if you have neither, or on Windows and macOS. NVIDIA needs [other flags](#gpu-acceleration).
- The media mount can be `:ro` if you only use Plex. Emby, and Jellyfin by default, save previews beside each video.
- Delete the `/plex` line if you have no Plex server.
- For local time in logs and schedules, add `-v /etc/localtime:/etc/localtime:ro` on Linux. If your host has no `/etc/localtime` (some NAS devices), use `-e TZ=America/New_York` with your [timezone](https://en.wikipedia.org/wiki/List_of_tz_database_time_zones) instead.

If you mount your media at the same path your server uses, you need no path mappings. More [environment variables](reference.md#environment-variables) are in the reference.

### Step 2: Choose an access token

Open `http://YOUR_SERVER_IP:8080` and choose an access token of at least 8 characters. You sign in with it from then on.

Whoever opens the page first chooses, so do this right after you start the container. If the page asks you to sign in instead, a token is already set: [read it from the container](#authentication-token).

### Step 3: Complete the setup wizard

You can close the wizard at any step and carry on later.

1. On **Server type**, click **Plex**, **Emby** or **Jellyfin** and connect.
   - For Plex, click **Sign in with Plex**, then **Next**. If plex.tv is blocked, open **Can't reach plex.tv? Enter server details manually**, enter the URL and token, and click **Test connection** first.
   - For Emby and Jellyfin, enter the server's URL, such as `http://192.168.1.10:8096`, and how you sign in. Click **Test connection**, then **Save and continue**. Jellyfin's **Quick Connect** needs an admin to turn it on first, under **Server → Quick Connect** in Jellyfin.
2. On **Connect** (Plex only), pick the server and tick the libraries that get previews.
3. On **Files**, the app checks that its container can read one video from each library folder. For Plex, also check the **Plex config folder** (usually `/plex`). For Emby and Jellyfin, tick the libraries that get previews. If your server and this container use different folders, click **Use this mapping**. If the media isn't mounted, or is mounted read-only, it says which volume to change.
4. On **Hardware**, check that your GPU is listed. Each GPU that works gets one worker. If yours isn't listed, recreate the container with its [GPU flags](#gpu-acceleration).
5. On **Try it**, click **Make previews** to make one video's previews and see them. Under **What to do next**, **Change them** fixes server settings that would hide your previews, and **Start** makes previews for all your libraries.

**Skip for now** on the first step ends the wizard. You can then add servers yourself.

Add more servers with **Servers → Add server**.

---

## Recommended media-server settings

Turn off each server's own preview generation, so it doesn't repeat the work on its CPU:

- **Plex:** set **Settings → Library → Generate video preview thumbnails** to **Never**.
- **Emby:** turn off scan-time thumbnail extraction and chapter-image extraction on each library.
- **Jellyfin:** keep **Enable trickplay image extraction** on for each library. Jellyfin reads this app's previews only when it is on. Turn off **Extract trickplay images during the library scan** only if the Media Preview Bridge plugin is installed. Without the plugin, keep it on, or new previews wait for Jellyfin's daily trickplay task (3 AM by default).

[Setup Health](guides/previews-readiness.md) (**Servers → Edit**) checks these and can change them for you.

Next, add [Sonarr and Radarr webhooks](guides.md#webhook-integration) to process new imports, and a daily schedule such as `0 2 * * *` on the **Automation** page to catch what the webhooks miss.

---

## Access token<a id="authentication-token"></a>

The access token signs you in to this app. You choose it the first time you open the app, in [Step 2](#step-2-choose-an-access-token). If you forgot it, read it from the container:

```bash
docker exec media-preview-generator cat /config/auth.json
```

To set another one, add `WEB_AUTH_TOKEN=your-token` to the container's environment. It overrides the one you chose.

---

## Docker Compose

Copy [docker-compose.example.yml](https://github.com/stevezau/media_preview_generator/blob/dev/docker-compose.example.yml), adjust the volume paths, and follow its comments for your GPU. It has three services:

| Service | Start with |
|---------------|-----|
| GPU (Intel, AMD or NVIDIA) | `docker compose up -d` |
| CPU only | `docker compose --profile cpu up -d` |
| Unraid (Intel iGPU, or NVIDIA) | `docker compose --profile unraid up -d` |

> [!WARNING]
> Don't set `init: true`. The container will not start.

---

## GPU acceleration

**Settings → Processing options → GPU device tuning** lists the GPUs the app detected. To use a GPU in another machine, add it as a [worker node](remote-nodes.md).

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

The container finds the GPU's device groups at startup and adds its user to them. If you still see permission errors, pass the whole `/dev/dri` directory, as above. A single device such as `/dev/dri/renderD128` can stop other devices being found.

### NVIDIA GPU

On Linux, install the NVIDIA drivers and the [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/install-guide.html). On Windows, skip the toolkit. See [Windows](#windows).

Add these to the Step 1 command:

```bash
  --gpus all \
  -e NVIDIA_VISIBLE_DEVICES=all \
  -e NVIDIA_DRIVER_CAPABILITIES=all \
```

Use `all` for `NVIDIA_DRIVER_CAPABILITIES`. NVIDIA's default leaves out video decoding and the Vulkan driver that [Dolby Vision Profile 5](hdr-dolby-vision-thumbnails.md#nvidia-and-dolby-vision-profile-5) falls back on.

Use `--gpus all` or the NVIDIA runtime (`runtime: nvidia` in Compose). Passing `/dev/nvidia*` as devices gives the container the GPU but not the driver, so the GPU isn't detected and the log warns that the NVIDIA driver isn't in the container.

With two or more NVIDIA cards, choose which card each worker group uses in **Settings → Workers**.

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

Then use the Step 1 command with the [NVIDIA flags](#nvidia-gpu). Don't add `--device /dev/dri:/dev/dri`: under WSL2 it isn't a real GPU. Check that **GPU device tuning** lists your card with CUDA acceleration. WSL2 GPU detection is less reliable than a Linux host. If GPU jobs misbehave, use a Linux host. For Dolby Vision Profile 5 there, see [NVIDIA on Windows](hdr-dolby-vision-thumbnails.md#nvidia-on-windows-wsl2).

**AMD and Intel** GPUs are not used under Docker on Windows, so processing runs on the CPU. Add CPU workers in **Settings → Workers**, or run a [worker node](remote-nodes.md) on a Linux machine with the GPU.

**Plex installed on Windows (not in Docker):** previews work as they are. Intro & Credits, chapter thumbnails, loudness, voice activity and full Library Health counts need a [Plex database node](remote-nodes.md#set-up-a-plex-database-node) beside Plex. Its address is `http://host.docker.internal:9494`.

### macOS

Docker Desktop on macOS can't use the GPU, so processing runs on the CPU. On Apple silicon, Docker picks the native ARM64 image. Add CPU workers in **Settings → Workers**, or run the container on a Linux host. To use the GPU of a Mac with Apple silicon, install a [worker node](remote-nodes.md) on it natively.

**Plex installed on the Mac (not in Docker):** previews work as they are. Intro & Credits, chapter thumbnails, loudness, voice activity and full Library Health counts need a [Plex database node](remote-nodes.md#set-up-a-plex-database-node) beside Plex. Its address is `http://host.docker.internal:9494`. It needs a Mac with Apple silicon.

### Worker configuration

A **worker** processes one file at a time. More workers process more files at once and load the CPU or GPU more. Set them up in **worker groups** under **Settings → Workers**. For CPU-only, use CPU devices only. Start with a few and raise the count while you watch system load. See [Worker groups and availability](guides.md#worker-groups-and-availability).

---

## Unraid

Install the template from **Community Applications** (search for `media-preview-generator`), or use the `docker run` command below. The template's main fields are **Media Path** (`/media`), **Plex Config Folder** (`/plex`), **Config Path** (`/config`), **PUID** (`99`) and **PGID** (`100`). For an NVIDIA GPU, install the Nvidia-Driver plugin, add `--runtime=nvidia` to the template's **Extra Parameters**, and set **NVIDIA Visible Devices** to `all`. Then open `http://YOUR_UNRAID_IP:8080`, [choose an access token](#step-2-choose-an-access-token) and complete the [setup wizard](#step-3-complete-the-setup-wizard).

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

- `WEB_AUTH_TOKEN` is your access token. Set your own.
- `PUID=99` and `PGID=100` are Unraid's `nobody:users` account.
- `/data/plex` is the path Plex uses for media, so no path mapping is needed.
- For Emby, or Jellyfin in its default layout, change `:ro` on the media mount to `:rw`.

**NVIDIA:** install the Nvidia-Driver plugin from Community Applications. Replace `--device /dev/dri:/dev/dri` with `--runtime=nvidia`, and add `-e NVIDIA_VISIBLE_DEVICES=all` and `-e NVIDIA_DRIVER_CAPABILITIES=all`. Use `--runtime=nvidia`, not `--gpus all`. If you see `docker: Error response from daemon: AMD CDI spec not found`, you used `--gpus all`.

**Custom network with a fixed IP (br0, br1):** add `--network=br0 --ip=192.168.1.50` and leave out `-p 8080:8080`. The web UI is then at `http://192.168.1.50:8080`.

If previews fail to save into the Plex config folder, make it writable for PUID 99 and PGID 100:

```bash
chown -R 99:100 "/mnt/cache/appdata/plex/Library/Application Support/Plex Media Server/Media/"
chmod -R 775 "/mnt/cache/appdata/plex/Library/Application Support/Plex Media Server/Media/"
```

### Path mapping for Plex

You need a path mapping only when this container mounts media at a different path from Plex. For example, if Plex sees `/mnt/user/data/plex` as `/data/plex` and this container mounts it at `/media`, add a mapping in the wizard (**Files**, **Advanced**) or in **Servers → Edit → Path mappings**:

- **Path on the server:** `/data/plex`
- **Path in this app:** `/media`

See [Path mappings](reference.md#path-mappings) for more examples.

If you follow the TRaSH Guides, give the Plex container a second path (container path `/server/media/plex/`, host path `/mnt/user/media/plex/`), then point each Plex library at `/server/media/plex/<media-folder>`, for example `/server/media/plex/tv`. Mount the same host path in this container at the same container path and no mapping is needed.

---

## Networking

> [!IMPORTANT]
> Use a routable IP address for your media servers, not `localhost`, which the container can't use to reach your Docker host. For example `http://192.168.1.100:32400` (Plex) or `http://192.168.1.100:8096` (Emby or Jellyfin).

- Server on the same Docker host with host networking: run this app with `--network host`.
- Server on the same host on a bridge network: use the same network, or the server's IP and port.
- Server on a custom network (br1, macvlan): use the same network.
- Server on another machine: use a bridge network and the server's IP.

If Plex runs on another machine and you want Intro & Credits, chapter thumbnails, loudness or voice activity, run a [Plex database node](remote-nodes.md#set-up-a-plex-database-node) beside it.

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

Your `/config` folder is kept, so server connections, worker groups and schedules come back.

### Image tags

| Tag | Source | Use for |
|---|---|---|
| `:latest` | The latest GitHub release | Most people |
| `:5.x.y` | One specific release | Pinning a version |
| `:dev` | Every push to `dev` | Testing new changes. May break. |

See the [releases page](https://github.com/stevezau/media_preview_generator/releases) for versions and release notes. Before going back to an older version, read [Rolling back](guides.md#rolling-back-to-a-previous-version).

---

[Back to Docs](README.md) | [Main README](https://github.com/stevezau/media_preview_generator/blob/dev/README.md)
