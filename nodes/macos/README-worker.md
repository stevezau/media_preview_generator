# Worker node for macOS

Docker on a Mac can't use the GPU. A worker node installed natively on a Mac with Apple silicon can, for previews,
Intro & Credits, loudness analysis and voice activity. The app can run anywhere.

The node keeps the Mac awake while it runs.

## What you need

- A Mac with Apple silicon, signed in as the user who will run the node.
- The app's version, `X.Y.Z`. The node must run the same version, and the installer supports 5.6.0 and later.
- Your media mounted on this Mac (Finder or SMB). The installer mounts nothing.

Before macOS 15, the install has to compile OpenCV. It takes much longer and needs Xcode's command line tools:

```bash
xcode-select --install
```

### Network media on a Mac

After the first install, macOS asks at the Mac's screen to let python reach network volumes. Click **Allow**: until then,
jobs on network media wait. It asks again only when an update changes the Python build, and the installer says so.

For NFS media, mount with NFS v3 and `soft`. A hard mount that drops hangs the node.

## Before you upgrade

The installer replaces the FFmpeg that older nodes use. With an app older than 5.6.0, Dolby Vision Profile 5 files then
fail or come out with a green and purple tint. Update the app first, or at the same time, then [update the node](#update).

## Install

1. In the app, open **Settings → Nodes → Add node → Help with the work**.
2. Choose **Mac**.
3. Copy the command and paste it into Terminal on this Mac.

It downloads the installer and runs it, and the node connects to the app. The node starts at every login and gets a
[menu bar icon](../../docs/guides.md#menu-bar-icon).

If the app runs a dev build, always install with this command from the app. It names the exact build.

### Install a Mac node to add by address

Run these, with the app's version in place of both `X.Y.Z`:

```bash
mkdir -p ~/mpg-node && cd ~/mpg-node
curl -fsSLO --fail-early "https://raw.githubusercontent.com/stevezau/media_preview_generator/X.Y.Z/nodes/macos/{install-worker.sh,uninstall-worker.sh,_common.sh,micromamba.pins,worker-env.lock}"
chmod +x install-worker.sh uninstall-worker.sh
./install-worker.sh --version X.Y.Z
```

The installer prints an address and a key. Then [finish in the app](#finish-in-the-app).

### Mac installer options

| Option | What it does |
|---|---|
| `--app http://192.168.1.10:8080` | The app's address. The node calls the app there. |
| `--code XXXX-XXXX` | The code from **Add node**. Needed the first time with `--app`. |
| `--name gaming-pc` | The name the app shows for this node. |
| `--port 9495` | Uses another port (default 9494). |
| `--no-icon` | Leaves out the menu bar icon. |
| `--allow-firewall` | Lets other machines reach the node when the macOS firewall is on. |

Use `--port` if the Plex database node runs on the same Mac. `--allow-firewall` is only for a node added by address, and
asks for your password once.

### HDR files fail on a Mac

If HDR10 files fail with "Filter not found", or Dolby Vision Profile 5 files fail with a message about
`tonemap_videotoolbox`, the node's FFmpeg needs replacing. [Update the node](#update), even to the same version.

## Update

Update the node whenever you update the app. Every version needs its own installer. The node keeps its name, media
folders and worker groups, and stops for a short time while it installs.

### Update a Mac node that calls the app

1. Open the node's **Settings** tab in the app and click **New command**.
2. Run the command on this Mac. Add `--port` or `--no-icon` to the end if you installed with them.

### Update a Mac node added by address

Run these, with the new version in place of both `X.Y.Z`:

```bash
mkdir -p ~/mpg-node && cd ~/mpg-node
curl -fsSLO --fail-early "https://raw.githubusercontent.com/stevezau/media_preview_generator/X.Y.Z/nodes/macos/{install-worker.sh,uninstall-worker.sh,_common.sh,micromamba.pins,worker-env.lock}"
chmod +x install-worker.sh uninstall-worker.sh
./install-worker.sh --version X.Y.Z
```

Add `--port` or `--no-icon` if you installed with them.

## Finish in the app

This is for a node added by address.

1. [Enter its address and key](../../docs/remote-nodes.md#add-a-node-by-address).
2. On the node's **Media** tab, map each library's folder to where it is mounted on this Mac.
3. In **Settings → Workers**, add the node's GPU to a worker group.

## Uninstall

Run this in the folder with the installer, which is `~/mpg-node` after the app's command:

```bash
./uninstall-worker.sh
```

This removes the node, its login item, its firewall entry and its folder, including the key. The menu bar icon goes too,
unless the Plex database node is installed. Your media isn't touched.

Then delete the node under **Settings → Nodes** in the app.
