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

1. In the app, open **Settings → Nodes → Add node → Help with the work**. Choose what the other machine **Runs on**. For
   Docker, enter its **Media folder**. Check that **This app is at** shows an address the other machine can reach.
2. Copy the command and run it on the other machine. The dialog shows when the node connects. The node calls the app,
   so you open no port on it. The code in the command works once, for 30 minutes.
3. Click **Next: where it sees your media**. The app fills in where the node has each library's folder. Correct any that
   is wrong, click **Test access** (it checks real files from each library), then click **Save**. You can change the
   mappings later on the node's **Media** tab.
4. In **Settings → Workers**, add the node's GPU or CPU to a worker group. Its devices are listed under the node's
   name.

On a Mac with Apple silicon, choose **Mac**. The command installs the
[macOS worker node](https://github.com/stevezau/media_preview_generator/blob/dev/nodes/macos/README-worker.md), which
can use the GPU.

Update every worker node to the same version whenever you update the app. Until then it says **Update needed** and gets
no work.

## Set up a Plex database node

1. In the app, open **Settings → Nodes → Add node → Open Plex's database**. The link **Add a Plex database node** in your
   Plex server's **Connection** tab opens the same screen.
2. Choose what **Plex runs on**. For **Docker or Linux**, enter Plex's config folder and the user and group Plex runs as.
   The node can't write Plex's database as anyone else.
3. Copy the command and run it on the machine Plex runs on. The node's key is already in it.
4. Check the node's address and click **Connect**. The app calls this node, so port 9494 must be reachable from the app.
   With the app in Docker Desktop on the same Windows PC or Mac, the address is `http://host.docker.internal:9494`.
5. Under **Use it for**, pick your Plex server, then click **Add node**. You can change it later in
   **Servers → your Plex → Edit → Connection → Plex database**.

You can also install it one of these ways, then [add it by its address](#add-a-node-by-address):

- **Docker Compose:** use the [compose file](https://github.com/stevezau/media_preview_generator/blob/dev/nodes/plex-db/README.md).
- **Windows, with Plex as a service or started before anyone signs in:** download `PlexDbNode-windows.zip` from the
  newest **Plex database node** release on the
  [Releases page](https://github.com/stevezau/media_preview_generator/releases). Unzip it and, signed in as the Windows
  user Plex runs as, run `powershell -ExecutionPolicy Bypass -File .\install.ps1 -AtStartup -AddFirewallRule`. That user
  must be an administrator. See the
  [Windows node's README](https://github.com/stevezau/media_preview_generator/blob/dev/nodes/windows/README.md).
- **Mac:** the node needs Apple silicon. See the
  [macOS node's README](https://github.com/stevezau/media_preview_generator/blob/dev/nodes/macos/README.md) for its
  options.

## Add a node by address

For a Plex database node that already runs, a container with [both roles](guides.md#one-node-with-both-roles), or a
worker node you started without `APP_URL`. The app calls the node, so the node's port must be reachable from the app.

1. Open **Settings → Nodes → Add node** and click **Connect by address instead**.
2. Enter a name, the node's address (`http://gpu-box:9494`) and its key, then click **Connect**. A node without
   `NODE_KEY` prints its key once in its log (`docker logs media-preview-node`).
3. For a node that opens Plex's database, pick your Plex server under **Use it for**.
4. Click **Add node**, or **Next: where it sees your media** for a node that is also a worker.

If a new worker node can't reach the app but the app can reach it, start it with the command from **Add node**, changed:
leave out `APP_URL` and `NODE_CODE`, and add `-p 9494:9494`. Then add it by its address.

## More detail

The [nodes guide](guides.md#remote-nodes) covers node states, updating, moving and removing nodes, one node with
both roles, and reverse proxies. Environment variables are in the
[reference](reference.md#nodes).
