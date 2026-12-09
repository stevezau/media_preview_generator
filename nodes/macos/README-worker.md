# Worker node for macOS

Docker on a Mac can't use the GPU. A worker node installed natively gets GPU decoding and correct Dolby Vision
Profile 5 colours. Use it for previews, Intro & Credits and loudness analysis on a Mac with Apple silicon while the app
runs anywhere. It keeps the Mac awake while it runs.

## What you need

- A Mac with Apple silicon, signed in as the user who will run the node.
- The app's version, such as `X.Y.Z`. The node must match it.
- Your media mounted on this Mac (Finder or SMB). The installer mounts nothing.
- macOS asks once to let Python read network volumes: allow it at the Mac's screen. For NFS, mount with NFS v3 and
  `soft`, because a hard mount that drops hangs the node.

## Install

Download `install-worker.sh` and `uninstall-worker.sh` from this folder, then in Terminal:

```bash
chmod +x install-worker.sh uninstall-worker.sh
./install-worker.sh --version X.Y.Z
```

It installs Python and FFmpeg into `~/Library/Application Support/MediaPreviewGenerator/WorkerNode`, starts the node at
every login, and prints an address and a key. `--port` changes the port (default 9494). Run it again with the new
`--version` whenever you update the app: the key stays.

## Add it in the app

Open **Settings → Nodes → Add node** and enter the address and key. On the node's **Media** tab, map each library's
folder to where it is mounted on this Mac, then add the node's GPU to a worker group in **Settings → Workers**.

## Uninstall

```bash
./uninstall-worker.sh
```

This removes the node, its login entry and its folder, including the key. Then delete the node under **Settings → Nodes**.
