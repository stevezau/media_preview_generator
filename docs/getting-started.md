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

1. Docker on the machine that will run the app. The app runs in Docker and you use it in a web browser. There is no command line.
2. A Plex, Emby or Jellyfin server that the container can reach over the network. You can add more than one, in any mix.

---

## Volume mounts

| Container path | Holds | Mode | Needed |
|----------------|-------|------|--------|
| `/media` | Your media files | See below | Always |
| `/plex` | Plex's config folder, where Plex keeps its previews | `rw` | When you add a Plex server |
| `/config` | This app's settings, schedules and job history | `rw` | Always |

How to mount `/media` depends on your server:

| Server | Mount `/media` as |
|--------|-------------------|
| Plex only | `ro` or `rw` |
| Emby | `rw` |
| Jellyfin, default layout | `rw` |
| Jellyfin, [off-media mode](guides/previews-readiness.md#jellyfin-config-folder) | `ro` |

Emby previews, and Jellyfin's by default, are saved next to each video. On a read-only mount, each file fails for that server with "Could not write preview file: … Read-only file system". Other servers that have the same file still get their previews.

Those failed files are not retried. Fix the mount, then run the job again with **Missing only**.

Off-media mode keeps Jellyfin's media read-only. It needs the Media Preview Bridge plugin and Jellyfin's config folder mounted read-write in this app.

---

## Quick start (Docker)

On Unraid, follow [Unraid](#unraid) instead.

### Step 1: Run the container

1. Copy this command.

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

2. Replace the three `/path/to/...` paths with your own.
3. Change the GPU line to match your machine (below).
4. Run it.

#### Choose the GPU line for your machine

| Your machine | What to do with `--device /dev/dri:/dev/dri` |
|--------------|----------------------------------------------|
| Intel or AMD GPU on Linux | Keep it |
| NVIDIA GPU | Replace it with the [NVIDIA flags](#nvidia-gpu) |
| No GPU | Delete it |
| Windows with an Intel or AMD GPU, or macOS | Delete it (the CPU does the work) |

#### Other lines you may need to change

- No Plex server: delete the `/plex` line.
- Plex only: you can mount your media `:ro`.

For local time in logs and schedules on Linux, add this line:

```bash
  -v /etc/localtime:/etc/localtime:ro \
```

If your host has no `/etc/localtime` (some NAS devices), set your [timezone](https://en.wikipedia.org/wiki/List_of_tz_database_time_zones) instead:

```bash
  -e TZ=America/New_York \
```

If you mount your media at the same path your server uses, you need no [path mappings](reference.md#path-mappings). The reference lists more [environment variables](reference.md#environment-variables).

### Step 2: Choose an access token

The access token is the password for this app.

1. Open `http://YOUR_SERVER_IP:8080`.
2. Type an access token of at least 8 characters, then type it again.
3. Click **Continue**.

Do this right after you start the container, because whoever opens the page first chooses the token. If the page asks you to sign in instead, a token is already set: [read it from the container](#authentication-token).

### Step 3: Complete the setup wizard

The wizard connects your first server. You can close it at any step and carry on later. To add more servers afterwards, use **Servers → Add server**.

**Skip for now** on the first step ends the wizard without a server.

#### Connect Plex in the wizard

1. On **Server type**, click **Plex**.
2. Click **Sign in with Plex** and sign in.
3. Click **Next**.
4. On **Connect**, pick your server.
5. Tick the libraries that get previews, then click **Next**.

If your network blocks plex.tv, do this instead of steps 2 and 3:

1. Open **Can't reach plex.tv? Enter server details manually**.
2. Enter the server URL and your Plex token.
3. Click **Test connection**, then **Next**.

#### Connect Emby in the wizard

1. On **Server type**, click **Emby**.
2. Enter the server URL, such as `http://192.168.1.10:8096`.
3. Enter an admin account's **Username and password**, or choose **API key**.
4. Click **Test connection**.
5. Click **Save and continue**.

#### Connect Jellyfin in the wizard

1. In Jellyfin, turn on Quick Connect under **Server → Quick Connect** (needs an admin).
2. On **Server type** in the wizard, click **Jellyfin**.
3. Enter the server URL, such as `http://192.168.1.10:8096`.
4. Click **Start Quick Connect** and enter the code from your Jellyfin profile menu.
5. Click **Test connection**.
6. Click **Save and continue**.

You can choose **Username and password** (an admin account) or **API key** instead of Quick Connect.

#### Finish the setup wizard

1. On **Files**, check the **Plex config folder** (Plex only, usually `/plex`).
2. For Emby and Jellyfin, tick the libraries that get previews.
3. Wait while the app tries to open one video from each library folder. Fix what it reports, then click **Next**.
4. On **Hardware**, check that your GPU is listed, then click **Next**. Each GPU that works gets one worker.
5. On **Try it**, click **Make previews** to make one video's previews and see them.

If the **Files** step says your server and this app use different folders, click **Use this mapping**. If your GPU isn't listed, recreate the container with its [GPU flags](#gpu-acceleration).

Under **What to do next** on the last step:

- **Change them** fixes server settings that would hide your previews.
- **Start** makes previews for all your libraries.

---

## Recommended media-server settings

Turn off each server's own preview generation, so it doesn't do the same work again on its CPU. [Setup Health](guides/previews-readiness.md) (**Servers → Edit**) checks these settings and can change them for you.

| Server | Setting |
|--------|---------|
| Plex | Set **Settings → Library → Generate video preview thumbnails** to **Never**. |
| Emby | Turn off scan-time thumbnail extraction and chapter-image extraction on each library. |
| Jellyfin | Keep **Enable trickplay image extraction** on for each library. |

Jellyfin shows this app's previews only when **Enable trickplay image extraction** is on. You can also turn off **Extract trickplay images during the library scan**, but only with the Media Preview Bridge plugin installed. Without the plugin, new previews then wait for Jellyfin's daily trickplay task (3 AM by default).

Next:

- Add [Sonarr and Radarr webhooks](guides.md#webhook-integration) to process new imports.
- Add a daily schedule, such as `0 2 * * *`, on the **Automation** page to catch what the webhooks miss.

---

## Access token<a id="authentication-token"></a>

You choose the access token the first time you open the app ([Step 2](#step-2-choose-an-access-token)). If the container sets `WEB_AUTH_TOKEN`, that is the token instead.

If you forgot the one you chose, read it from the container:

```bash
docker exec media-preview-generator cat /config/auth.json
```

To set a different one, add this to the container's environment:

```bash
WEB_AUTH_TOKEN=your-token
```

Then recreate the container: `docker compose up -d` with Docker Compose. On Unraid, fill in **Access Token Override** in the container's settings and click **Apply**.

It overrides the token you chose.

---

## Docker Compose

1. Copy [docker-compose.example.yml](https://github.com/stevezau/media_preview_generator/blob/dev/docker-compose.example.yml) to `docker-compose.yml`.
2. Change the volume paths.
3. For an NVIDIA GPU, or for Emby or Jellyfin, make the changes below.
4. Start the service that fits your machine.

For Emby, or Jellyfin in its default layout, change `:ro` on the media volume to `:rw`.

For an NVIDIA GPU, comment out the `devices` block. Uncomment the `deploy` block and the two `NVIDIA_` lines (on Unraid, follow the comments in the Unraid service).

GPU (Intel, AMD or NVIDIA):

```bash
docker compose up -d
```

CPU only:

```bash
docker compose --profile cpu up -d
```

Unraid:

```bash
docker compose --profile unraid up -d
```

> [!WARNING]
> Don't set `init: true`. The container will not start.

---

## GPU acceleration

**Settings → Processing options → GPU device tuning** lists the GPUs the app found. To use a GPU in another machine, add that machine as a [worker node](remote-nodes.md).

### Supported GPUs

| GPU | Platform | Acceleration | Docker needs |
|-----|----------|--------------|--------------|
| NVIDIA | Linux | CUDA | NVIDIA Container Toolkit |
| AMD | Linux | VAAPI | Device passthrough |
| Intel | Linux | VAAPI | Device passthrough |
| NVIDIA | Windows | CUDA | Docker Desktop (WSL2) and `--gpus all` |
| AMD or Intel | Windows | None | CPU only |
| Any | macOS | None in Docker | CPU only |

A Mac with Apple silicon can use its GPU as a [worker node](remote-nodes.md) installed outside Docker.

### Intel iGPU (QuickSync)

1. Check that the device exists on the host. You should see `card0` and `renderD128`, or similar.

   ```bash
   ls -la /dev/dri
   ```

2. Keep this line in the Step 1 command:

   ```bash
     --device /dev/dri:/dev/dri \
   ```

Pass the whole `/dev/dri` folder. A single device such as `/dev/dri/renderD128` can stop other devices being found. The container adds its user to the GPU's device groups at startup.

### NVIDIA GPU

1. On Linux, install the NVIDIA driver and the [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/install-guide.html). On Windows, see [Windows](#windows) instead of installing the toolkit.
2. Add these lines to the Step 1 command, in place of the `--device` line:

   ```bash
     --gpus all \
     -e NVIDIA_VISIBLE_DEVICES=all \
     -e NVIDIA_DRIVER_CAPABILITIES=all \
   ```

Keep `NVIDIA_DRIVER_CAPABILITIES` set to `all`. NVIDIA's default leaves out video decoding and the Vulkan driver that [Dolby Vision Profile 5](hdr-dolby-vision-thumbnails.md#nvidia-and-dolby-vision-profile-5) falls back on.

Don't pass `/dev/nvidia*` as devices. The container then gets the GPU without its driver, so the GPU isn't detected.

With two or more NVIDIA cards, choose the card for each worker group in **Settings → Workers**.

#### NVIDIA in Docker Compose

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

`runtime: nvidia` works too, in place of the `deploy` block.

### AMD GPU

1. Install the VAAPI drivers (Mesa) on the host.
2. Keep this line in the Step 1 command:

   ```bash
     --device /dev/dri:/dev/dri \
   ```

### Windows

What works under Docker Desktop on Windows:

| GPU | Result |
|-----|--------|
| NVIDIA | Uses the GPU |
| AMD or Intel | Runs on the CPU |

#### Use an NVIDIA GPU on Windows

1. In Docker Desktop, turn on **Settings → General → Use the WSL 2 based engine**. The Hyper-V backend has no GPU support.
2. Install a current NVIDIA Windows driver with WSL2 GPU support.
3. Update the WSL2 kernel:

   ```bash
   wsl --update
   ```

4. Run the Step 1 command with the [NVIDIA flags](#nvidia-gpu). Don't add `--device /dev/dri:/dev/dri`: under WSL2 it isn't a real GPU.
5. In the app, check that **GPU device tuning** lists your card with CUDA.

GPU detection is less reliable under WSL2 than on a Linux host. If GPU jobs misbehave, use a Linux host. For Dolby Vision Profile 5, see [NVIDIA on Windows](hdr-dolby-vision-thumbnails.md#nvidia-on-windows-wsl2).

#### Use an AMD or Intel GPU from Windows

Add CPU workers in **Settings → Workers**. To use the GPU, run a [worker node](remote-nodes.md) on a Linux machine that has it.

#### Plex installed on Windows without Docker

Previews work as they are. These also need a [Plex database node](remote-nodes.md#set-up-a-plex-database-node) beside Plex:

- Intro & Credits
- chapter thumbnails
- loudness analysis
- voice activity
- full Library Health counts

The node's address is `http://host.docker.internal:9494`.

### macOS

Docker Desktop on macOS can't use the GPU, so the CPU does the work. Add CPU workers in **Settings → Workers**. On Apple silicon, Docker picks the native ARM64 image.

To use a Mac's Apple silicon GPU, install a [worker node](remote-nodes.md) on the Mac outside Docker.

#### Plex installed on the Mac without Docker

Previews work as they are. Intro & Credits, chapter thumbnails, loudness analysis, voice activity and full Library Health counts also need a [Plex database node](remote-nodes.md#set-up-a-plex-database-node) beside Plex.

The node needs a Mac with Apple silicon. Its address is `http://host.docker.internal:9494`, or with the port the installer printed.

### Worker configuration

A **worker** processes one file at a time. More workers process more files at once and put more load on the CPU or GPU.

1. Open **Settings → Workers**.
2. Set the worker counts in your worker groups. For CPU only, use CPU devices only.
3. Start with a few, then raise the count while you watch the system load.

See [Worker groups and availability](guides.md#worker-groups-and-availability).

---

## Unraid

1. In **Community Applications**, search for `media-preview-generator` and install the template.
2. Set the fields below.
3. Open `http://YOUR_UNRAID_IP:8080`.
4. [Choose an access token](#step-2-choose-an-access-token).
5. Complete the [setup wizard](#step-3-complete-the-setup-wizard).

| Template field | Container path | Value |
|----------------|----------------|-------|
| **Media Path** | `/media` | Your media share |
| **Plex Config Folder** | `/plex` | Plex's appdata folder, or empty without Plex |
| **Config Path** | `/config` | This app's appdata folder |
| **PUID** | | `99` |
| **PGID** | | `100` |

For Emby, or Jellyfin in its default layout, change **Media Path** from Read Only to Read/Write.

### Use an NVIDIA GPU with the Unraid template

1. Install the Nvidia-Driver plugin from Community Applications.
2. Add `--runtime=nvidia` to the template's **Extra Parameters**.
3. Set **NVIDIA Visible Devices** to `all`.
4. Leave **NVIDIA Driver Capabilities** at `all`.

If your server has no Intel or AMD GPU and the container fails with a `/dev/dri` error, remove the **Intel GPU Device** field.

### Manual docker run (Intel iGPU)

Use this if you don't want the template. Replace the access token and the paths with your own.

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

- `PUID=99` and `PGID=100` are Unraid's `nobody:users` account.
- `/data/plex` is the path Plex uses for media, so you need no path mapping.

For Emby, or Jellyfin in its default layout, change `:ro` on the media mount to `:rw`.

#### Change the manual command for NVIDIA

1. Install the Nvidia-Driver plugin from Community Applications.
2. Replace the `--device` line with these lines:

   ```bash
     --runtime=nvidia \
     -e NVIDIA_VISIBLE_DEVICES=all \
     -e NVIDIA_DRIVER_CAPABILITIES=all \
   ```

Use `--runtime=nvidia` on Unraid. `--gpus all` fails there with `AMD CDI spec not found`.

#### Give the container its own IP on Unraid

For a custom network with a fixed IP (br0, br1), leave out `-p 8080:8080` and add:

```bash
  --network=br0 --ip=192.168.1.50 \
```

The web UI is then at `http://192.168.1.50:8080`.

#### Fix previews that fail to save on Unraid

Make Plex's `Media` folder writable for PUID 99 and PGID 100:

```bash
chown -R 99:100 "/mnt/cache/appdata/plex/Library/Application Support/Plex Media Server/Media/"
chmod -R 775 "/mnt/cache/appdata/plex/Library/Application Support/Plex Media Server/Media/"
```

### Path mapping for Plex

You need a path mapping only when this container sees your media at a different path from Plex. For example, Plex sees `/mnt/user/data/plex` as `/data/plex`, and this container mounts it at `/media`.

Add the mapping in the wizard (**Files**, then **Advanced**) or in **Servers → Edit → Path mappings**:

| Field | Value |
|-------|-------|
| **Path on the server** | `/data/plex` |
| **Path in this app** | `/media` |

See [Path mappings](reference.md#path-mappings) for more examples.

#### Path setup for TRaSH Guides users

1. Give the Plex container a second path: host path `/mnt/user/media/plex/`, container path `/server/media/plex/`.
2. Point each Plex library at `/server/media/plex/<media-folder>`, for example `/server/media/plex/tv`.
3. Mount the same host path in this container at the same container path.

You then need no path mapping.

---

## Networking

> [!IMPORTANT]
> Don't use `localhost` for your media server's address. Inside the container it means the container itself. Use the server's IP, for example `http://192.168.1.100:32400` (Plex) or `http://192.168.1.100:8096` (Emby or Jellyfin).

| Where the media server is | What to do |
|---------------------------|------------|
| Same Docker host, host networking | Run this app with `--network host`. |
| Same Docker host, bridge network | Use the same network, or the server's IP and port. |
| Same Docker host, custom network (br1, macvlan) | Use the same network. |
| Another machine | Use a bridge network and the server's IP. |

If Plex runs on another machine, some features need a [Plex database node](remote-nodes.md#set-up-a-plex-database-node) beside it: Intro & Credits, chapter thumbnails, loudness analysis and voice activity.

---

## Common operations

### View logs

```bash
docker logs media-preview-generator
```

To follow the log as it grows:

```bash
docker logs -f media-preview-generator
```

### Update

Your `/config` folder is kept, so server connections, worker groups and schedules come back.

#### Update with Docker Compose

```bash
docker compose pull
docker compose up -d
```

If you start the CPU or Unraid service, add the same `--profile` to both commands.

#### Update with docker run

Get the new image and remove the old container. Then run your original `docker run` command again.

```bash
docker pull stevezzau/media_preview_generator:latest
docker stop media-preview-generator
docker rm media-preview-generator
```

### Image tags

| Tag | Source | Use for |
|---|---|---|
| `:latest` | The latest GitHub release | Most people |
| `:5.x.y` | One specific release | Pinning a version |
| `:dev` | Every push to `dev` | Testing new changes. May break. |

See the [releases page](https://github.com/stevezau/media_preview_generator/releases) for versions and release notes. Before going back to an older version, read [Rolling back](guides.md#rolling-back-to-a-previous-version).

---

[Back to Docs](README.md) · [Main README](https://github.com/stevezau/media_preview_generator/blob/dev/README.md)
