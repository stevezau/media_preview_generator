# Nodes

A node is another machine that runs part of the app's work. The app keeps the queue, the schedules, your server tokens
and every write to your servers. There are two kinds:

| Kind | Use it to | Runs on |
|---|---|---|
| Worker node | Lend a GPU or CPU for previews, Intro & Credits detection, loudness and voice activity. | Any machine that can read your media. |
| Plex database node | Get markers, chapter thumbnails, loudness, voice activity and Library Health counts into a Plex that runs on another machine. | The machine Plex runs on. |

The Plex database node image is named `plex-marker-agent`.

Overview with screenshots: [Nodes](https://mediapreviewgenerator.dev/remote-nodes/). Node states and more:
[the nodes guide](https://mediapreviewgenerator.dev/guides/#remote-nodes).

## Worker node

A worker node is the app's own image started with `MODE=node`. On a Mac with Apple silicon, install it natively
instead, so it can use the GPU: see [`macos/README-worker.md`](macos/README-worker.md).

You need:

- Docker on the other machine.
- Read access to your media from that machine.
- The app's exact image tag. A worker node must run the same version as the app.

Steps:

1. In the app, open **Settings → Nodes → Add node → Help with the work**. Choose what the node runs on. For Docker, enter
   where that machine has your media.
2. Copy the command and run it on the other machine. The node connects to the app by itself. Prefer Compose? Use
   [`worker/docker-compose.yml`](worker/docker-compose.yml).
3. Click **Next: where it sees your media**. Map each library folder to the folder the node sees, click
   **Test access**, then **Save**. You can change the mappings later on the node's **Media** tab.
4. In **Settings → Workers**, add the node's GPU or CPU to a worker group.

If the node can't reach the app, [add it by address](https://mediapreviewgenerator.dev/remote-nodes/#add-a-node-by-address)
instead.

Settings:

| Variable | What it does |
|---|---|
| `MODE=node` | Starts the node instead of the app. |
| `APP_URL` | The app's address, as the node reaches it. The node calls the app there. |
| `NODE_CODE` | The one-time code from **Add node**. Needed the first time. |
| `NODE_NAME` | The name the app shows. Default: the hostname. |
| `NODE_PORT` | For a node added by address: the port it listens on inside the container (default `9494`). Change the published port (`-p`) to match. |
| `NODE_KEY` | For a node added by address: your own key instead of a generated one: 16 to 200 printable characters, no spaces. Make one with `openssl rand -hex 24`. |
| `FILE__NODE_KEY` | The path of a file holding the key, such as a Docker secret. Any node setting works this way except `MODE`, `PUID`, `PGID` and `TZ`. |

All node settings are in the [reference](https://mediapreviewgenerator.dev/reference/#nodes).

### Update a worker node

Update the node to the app's tag whenever you update the app. Until then the node shows **Update needed** and gets no work.

1. Use the new tag in your compose file or `docker run` command.
2. Compose: `docker compose pull && docker compose up -d`. Plain Docker: `docker pull`, then
   `docker stop media-preview-node && docker rm media-preview-node`, then the same `docker run` again.

`/config` stays, so the node keeps its id and key. Watchtower can update it too.

### Remove a worker node

Click **Remove** (the bin) on its card under **Settings → Nodes**. It leaves its worker groups, and a group with no other
device is removed too. Then stop it on its machine:
`docker stop media-preview-node && docker rm media-preview-node`.

## Plex database node

In the app, open **Settings → Nodes → Add node → Open Plex's database**. It gives you the command to run beside Plex, then
connects to the node and asks which Plex server to use it for.

To install it another way:

- Plex in Docker, or on Linux, Unraid or a NAS: use the container in [`plex-db/`](plex-db/).
- Plex installed on Windows: use the Windows program in [`windows/`](windows/).
- Plex installed on a Mac with Apple silicon: use the macOS program in [`macos/`](macos/).

Then add it with **Add node → Connect by address instead**.

Its version doesn't have to match the app's. The app says when it needs an update.
