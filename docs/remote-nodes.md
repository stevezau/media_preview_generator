---
title: Use another machine's GPU for Plex, Emby and Jellyfin previews
heading: Use another machine's GPU, or reach Plex on another machine
description: Lend the app another machine's GPU with a worker node, or run a Plex database node beside Plex for markers, loudness and voice activity.
---

A **node** is another machine that runs part of the app's work and sends the result back. The app keeps the queue, the schedules,
your server tokens and every write to your servers.

![The Nodes page with two Ready nodes: gpu-box, a Linux worker node, and plex-windows, a Plex database node](images/nodes.webp)

## Do you need one?

- Your GPU is in a different machine from the app, or you have GPUs in more than one machine: use a **worker node**.
- Plex runs on another machine, or is installed on Windows or macOS without Docker, and you want Intro & Credits markers,
  chapter thumbnails, loudness or voice activity in it: use a **Plex database node**. Previews alone only need Plex's config
  folder mounted.

If the app runs on the same machine as the GPU and Plex in Docker, you don't need a node.

## Two kinds of node

- A **worker node** lends its GPU or CPU for previews, Intro & Credits detection, loudness and voice activity. It must be able
  to read your media. It never gets a server token and writes nothing outside its own temp folder.
- A **Plex database node** runs on the machine Plex runs on (Docker, Windows or macOS) and opens Plex's database there.

One container on the Plex machine can be [both](guides.md#one-node-with-both-roles).

## Set up a worker node

1. In the app, open **Settings → Nodes → Add node**. Choose what the other machine **Runs on**. For Docker, enter its
   **Media folder**. Check that **This app is at** shows an address the other machine can reach.
2. Copy the command and run it on the other machine. The dialog shows when the node connects. The node calls the app,
   so you open no port on it. The code in the command works once, for 30 minutes.
3. Click **Next: where it sees your media**. The app fills in where the node has each library's folder. Correct any that
   is wrong, click **Test access** (it checks real files from each library), then click **Save**. You can change the
   mappings later on the node's **Media** tab.
4. In **Settings → Workers**, add the node's GPU or CPU to a worker group. Its devices are listed under the node's
   name.

On a Mac with Apple silicon, choose **Mac**. The command installs the
[macOS worker node](https://github.com/stevezau/media_preview_generator/blob/dev/nodes/macos/README-worker.md), which
can use the GPU. It needs a released version of the app.

Update every worker node to the same version whenever you update the app. Until then it says **Update needed** and gets
no work.

## Set up a Plex database node

- **Plex in Docker, or on Linux, Unraid or a NAS:** run the `ghcr.io/stevezau/plex-marker-agent` image beside Plex
  with Plex's config folder mounted. The [compose file and settings](https://github.com/stevezau/media_preview_generator/blob/dev/nodes/plex-db/README.md)
  name the current tag.
- **Plex installed on Windows:** download `PlexDbNode-windows.zip` from the newest **Plex database node** release on
  the [Releases page](https://github.com/stevezau/media_preview_generator/releases). Unzip it and, signed in as the
  Windows user Plex runs as, run `powershell -ExecutionPolicy Bypass -File .\install.ps1`. If Plex runs as a service
  or starts before anyone signs in, add `-AtStartup` (that user must be an administrator), plus `-AddFirewallRule`
  when the app is on another machine. With the app in Docker Desktop on the same PC, the node's address is
  `http://host.docker.internal:9494`. See the [Windows node's README](https://github.com/stevezau/media_preview_generator/blob/dev/nodes/windows/README.md).
- **Plex installed on a Mac with Apple silicon:** download `PlexDbNode-macos.tar.gz` from the same release. In Terminal,
  signed in as the user Plex runs as, run `tar -xzf PlexDbNode-macos.tar.gz` and `./PlexDbNode-macos/install.sh`. Add
  `--allow-firewall` when the macOS firewall is on and the app is on another machine. With the app in Docker Desktop
  on the same Mac, the node's address is `http://host.docker.internal:9494`. See the
  [macOS node's README](https://github.com/stevezau/media_preview_generator/blob/dev/nodes/macos/README.md).

Then [add it by its address](#add-a-node-by-address), and pick it in
**Servers → your Plex → Edit → Connection → Plex database**.

## Add a node by address

For a Plex database node, a container with [both roles](guides.md#one-node-with-both-roles), or a worker node that is
already running without the app's address. The app calls the node, so the node's port must be reachable from the app.

1. Open **Settings → Nodes → Add node** and click **Connect by address instead**.
2. Enter a name, the node's address (`http://gpu-box:9494`) and its key, then click **Connect**. A node without
   `NODE_KEY` prints its key once in its log (`docker logs media-preview-node`).

If a new worker node can't reach the app but the app can reach it, start it with the command from **Add node**, changed:
leave out `APP_URL` and `NODE_CODE`, and add `-p 9494:9494`. Then add it by its address.

## More detail

The [nodes guide](guides.md#remote-nodes) covers node states, updating, moving and removing nodes, one node with
both roles, and reverse proxies. Environment variables are in the
[reference](reference.md#nodes).
