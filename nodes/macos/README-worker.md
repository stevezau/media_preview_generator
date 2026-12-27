# Worker node for macOS

Docker on a Mac can't use the GPU. A worker node installed natively on a Mac with Apple silicon can, for previews,
Intro & Credits, loudness analysis and voice activity. The app can run anywhere. The node keeps the Mac awake while it
runs.

## What you need

- A Mac with Apple silicon, signed in as the user who will run the node. Before macOS 15 the install has to compile
  OpenCV: it takes much longer and needs Xcode's command line tools (`xcode-select --install`).
- The app's version, `X.Y.Z`: the node must run the same version as the app. The installer supports 5.6.0 and later.
  For an app that runs a dev build, use the command the app shows: it names the exact build with `--commit`.
- Your media mounted on this Mac (Finder or SMB). The installer mounts nothing.
- After the first install, macOS asks at the Mac's screen to let python reach network volumes. It asks again only
  when an update changes the Python build, and the installer says so. Click **Allow**: until then, jobs on
  network media wait.
- For NFS media, mount with NFS v3 and `soft`: a hard mount that drops hangs the node.

## Before you upgrade

The installer replaces the FFmpeg that older nodes use. With an app older than 5.6.0, Dolby Vision Profile 5 files
then fail or come out with a green and purple tint. Update the app first, or at the same time, then
[update the node](#update).

## Install

In the app, open **Settings → Nodes → Add node**, choose **Mac**, then paste the command it shows into Terminal on this
Mac. It downloads the installer and runs it, and the node connects to the app.

To add the node by address instead, download [`install-worker.sh`](install-worker.sh),
[`uninstall-worker.sh`](uninstall-worker.sh), [`_common.sh`](_common.sh), [`micromamba.pins`](micromamba.pins) and
[`worker-env.lock`](worker-env.lock) from this folder into one folder, then in Terminal, from that folder:

```bash
chmod +x install-worker.sh uninstall-worker.sh
./install-worker.sh --version X.Y.Z
```

The installer puts Python and FFmpeg into `~/Library/Application Support/MediaPreviewGenerator/WorkerNode`, and starts
the node at every login. A first install without `--app` prints an address and a key.

The FFmpeg is jellyfin-ffmpeg's macOS build. If HDR10 files fail with "Filter not found", or Dolby Vision Profile 5
files fail with a message about `tonemap_videotoolbox`, download `install-worker.sh` and its files again, then run
`install-worker.sh --version X.Y.Z` to replace FFmpeg.

| Option | What it does |
|---|---|
| `--app http://192.168.1.10:8080` | The app's address. The node calls the app there. |
| `--code XXXX-XXXX` | The code from **Add node**. Needed the first time with `--app`. |
| `--name gaming-pc` | The name the app shows for this node. |
| `--port 9495` | Uses another port (default 9494). Use another port if the Plex database node runs on the same Mac. |
| `--no-icon` | Leaves out the menu bar icon. |
| `--allow-firewall` | Only for a node added by address: lets other machines reach it when the macOS firewall is on. Asks for your password once. |

The firewall entry is for the node's own `python`.

The node also gets a [menu bar icon](../../docs/guides.md#menu-bar-icon).

## Update

Update the node whenever you update the app. Every version needs its own installer:

- **The node calls the app:** click **New command** on the node's **Settings** tab in the app, and run the command on this Mac.
- **Added by address:** download the installer's files again, from the new version's tag into one folder. In that folder,
  run `chmod +x install-worker.sh uninstall-worker.sh`, then `./install-worker.sh --version X.Y.Z`.

The node keeps its name, media folders and worker groups. It stops for a short time while it installs.

## Finish in the app

For a node added by address, [enter its address and key](../../docs/remote-nodes.md#add-a-node-by-address). On the
node's **Media** tab, map each library's folder to where it is mounted on this Mac, then add the node's GPU to a worker
group in **Settings → Workers**.

## Uninstall

In the folder with the installer, which is `~/mpg-node` after the app's command:

```bash
./uninstall-worker.sh
```

This removes the node, its login item, its firewall entry (if you added one) and its folder, including the key. The menu
bar icon goes too, unless the Plex database node is installed too. Then delete the node under **Settings → Nodes**.
