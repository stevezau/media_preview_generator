# Worker node for macOS

Docker on a Mac can't use the GPU. A worker node installed natively decodes video and reads credit text on the GPU.
Use it for previews, Intro & Credits, loudness analysis and voice activity on a Mac with Apple silicon while the app
runs anywhere. It keeps the Mac awake while it runs.

## What you need

- A Mac with Apple silicon, signed in as the user who will run the node. Before macOS 15 the install has to compile
  OpenCV: it takes much longer and needs Xcode's command line tools (`xcode-select --install`).
- The app's version, `X.Y.Z`: the node must run the same version as the app. The installer supports 5.6.0 and later.
- Your media mounted on this Mac (Finder or SMB). The installer mounts nothing.
- After the first install, macOS asks at the Mac's screen to let python reach network volumes. It asks again only
  when an update changes the Python build, and the installer says so. Click **Allow**: until then, jobs on
  network media wait.
- For NFS media, mount with NFS v3 and `soft`: a hard mount that drops hangs the node.

## Before you upgrade

The installer replaces the FFmpeg that older nodes use. An app older than 5.6.0 can't send Dolby Vision Profile 5
files to the new FFmpeg: it uses a tone-mapping method the new FFmpeg doesn't have, so those files fail or come
out with a green and purple tint. Update the app first, or at the same time, then run the installer with the new
`--version`.

## Install

Download [`install-worker.sh`](install-worker.sh), [`uninstall-worker.sh`](uninstall-worker.sh),
[`_common.sh`](_common.sh), [`micromamba.pins`](micromamba.pins) and [`worker-env.lock`](worker-env.lock) from this
folder into one folder, then in Terminal, from that folder:

```bash
chmod +x install-worker.sh uninstall-worker.sh
./install-worker.sh --version X.Y.Z
```

It installs Python and FFmpeg into `~/Library/Application Support/MediaPreviewGenerator/WorkerNode`, starts the node at
every login, and prints an address and a key. Run it again with the new `--version` whenever you update the app: the
key stays. An update stops the node for a short time while it installs.

The FFmpeg is jellyfin-ffmpeg's macOS build. If HDR10 files fail with "Filter not found", or Dolby Vision Profile 5
files fail with a message about `tonemap_videotoolbox`, download `install-worker.sh` and its files again, then run
`install-worker.sh --version X.Y.Z` to replace FFmpeg.

| Option | What it does |
|---|---|
| `--port 9495` | Listens on another port (default 9494). Use another port if the Plex database node runs on the same Mac. |
| `--allow-firewall` | Lets other machines reach the node when the macOS firewall is on. Asks for your password once. |

The firewall entry names the environment's `python`.

## Add it in the app

Open **Settings → Nodes → Add node** and enter a name for the node, the address and the key. On the node's **Media**
tab, map each library's folder to where it is mounted on this Mac, then add the node's GPU to a worker group in
**Settings → Workers**.

## Uninstall

```bash
./uninstall-worker.sh
```

This removes the node, its login item, its firewall entry (if you added one) and its folder, including the key. Then
delete the node under **Settings → Nodes**.
