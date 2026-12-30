---
title: Use another machine's GPU for Plex, Emby and Jellyfin previews
heading: Use another machine's GPU, or reach Plex on another machine
description: Lend the app another machine's GPU with a worker node, or run a Plex database node beside Plex for markers, loudness and voice activity.
---

A **node** is another machine that runs part of the app's work and sends the result back. The app keeps the queue, the
schedules, your server tokens and every write to your servers.

![The Nodes page with two Ready nodes: gpu-box, a Linux worker node, and plex-windows, a Plex database node](images/nodes.webp)

## Do you need one?

| Your setup | What you need |
|---|---|
| The GPU is in a different machine from the app, or you have GPUs in more than one machine. | A **worker node** |
| Plex is on another machine, or installed on Windows or macOS without Docker. | A **Plex database node** |
| The app, the GPU and Plex in Docker are all on one machine. | No node |

You only need the Plex database node for Intro & Credits markers, chapter thumbnails, loudness or voice activity in Plex,
and for Library Health's counts of them.
For previews alone, mounting Plex's config folder is enough.

## Two kinds of node

- A **worker node** lends its GPU or CPU for previews, Intro & Credits detection, loudness and voice activity. It must be
  able to read your media, and it never gets a server token or writes outside its own temp folder.
- A **Plex database node** runs on the machine Plex runs on (Docker, Windows or macOS) and opens Plex's database there.

One container on the Plex machine can be [both](guides.md#one-node-with-both-roles).

## Set up a worker node

You need Docker on the other machine, or a Mac with Apple silicon. For an NVIDIA GPU, Docker also needs the NVIDIA
Container Toolkit.

1. In the app, open **Settings → Nodes → Add node → Help with the work**.
2. Choose what the other machine **Runs on**.
3. For Docker, enter its **Media folder**: where that machine has your media.
4. Check that **This app is at** shows an address the other machine can reach.
5. Copy the command and run it on the other machine. The code in it works once, for 30 minutes.
6. When the dialog shows the node has connected, click **Next: where it sees your media**.
7. The app fills in where the node has each library's folder. Correct any that is wrong.
8. Click **Test access**, which checks real files, then click **Save**.
9. In **Settings → Workers**, add the node's GPU or CPU to a worker group. Its devices are listed under the node's name.

The node calls the app, so you open no port on it. You can change the folder mappings later on the node's **Media** tab.

### A worker node on a Mac

Choose **Mac** in step 2. The command installs the
[macOS worker node](https://github.com/stevezau/media_preview_generator/blob/dev/nodes/macos/README-worker.md), which can
use the GPU.

### Keep worker nodes up to date

Whenever you update the app, update every worker node to the same version. Until then it shows **Update needed** and gets
no work. See [Updating a node](guides.md#updating-a-node).

## Set up a Plex database node

1. In the app, open **Settings → Nodes → Add node → Open Plex's database**. The **Add a Plex database node** link on your
   Plex server's **Connection** tab opens the same screen.
2. Choose what **Plex runs on**.
3. For **Docker or Linux**, enter **Plex's config folder** and the **User and group** Plex runs as. The node can't write
   Plex's database as anyone else.
4. Copy the command and run it on the machine Plex runs on. The node's key is already in it.
5. Check the node's address and click **Connect**.
6. Under **Use it for**, pick your Plex server, then click **Add node**.

The app calls this node, so the app must be able to reach port 9494 on it. With the app in Docker Desktop on the same
Windows PC or Mac, the address is `http://host.docker.internal:9494`. On a Mac, use the port the installer printed.

You can change the node later in **Servers → your Plex → Edit → Connection → Plex database**.

### Other ways to install it

After any of these, [add the node by its address](#add-a-node-by-address).

#### Plex database node with Docker Compose

Use the [compose file](https://github.com/stevezau/media_preview_generator/blob/dev/nodes/plex-db/README.md).

#### Plex database node for a Windows service

Use this when Plex runs as a Windows service, or must have the node before anyone signs in. The Windows user Plex runs as
must be an administrator.

1. Download `PlexDbNode-windows.zip` from the newest **Plex database node** release on the
   [Releases page](https://github.com/stevezau/media_preview_generator/releases).
2. Unzip it.
3. Signed in as the Windows user Plex runs as, open PowerShell in that folder and run:

```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1 -AtStartup -AddFirewallRule
```

The [Windows node's README](https://github.com/stevezau/media_preview_generator/blob/dev/nodes/windows/README.md) has the
other options.

#### Plex database node on a Mac

The node needs Apple silicon. See the
[macOS node's README](https://github.com/stevezau/media_preview_generator/blob/dev/nodes/macos/README.md).

## Add a node by address

Use this for:

- a Plex database node that already runs
- a container with [both roles](guides.md#one-node-with-both-roles)
- a worker node you started without `APP_URL`

The app calls the node, so the app must be able to reach the node's port.

1. Open **Settings → Nodes → Add node** and click **Connect by address instead**.
2. Enter a name, the node's address (such as `http://gpu-box:9494`) and its key.
3. Click **Connect**.
4. For a node that opens Plex's database, pick your Plex server under **Use it for**.
5. Click **Add node**, or **Next: where it sees your media** for a node that is also a worker.

A Docker node without `NODE_KEY` prints its key once in its log:

```bash
docker logs media-preview-node
```

For the Plex database node's own container, the name is `plex-marker-agent`.

### A worker node that can't reach the app

If the app can reach the node, start it with the command from **Add node**, changed like this. Then add it by its address.

- Leave out `APP_URL` and `NODE_CODE`.
- Add `-p 9494:9494`.

## More detail

- [Nodes guide](guides.md#remote-nodes): node states, updating, moving and removing nodes, both roles, reverse proxies.
- [Reference](reference.md#nodes): environment variables.
