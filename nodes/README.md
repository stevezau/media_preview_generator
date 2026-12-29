# Nodes

A node is another machine that runs part of the app's work. The app keeps the queue, the schedules, your server tokens
and every write to your servers. There are two kinds:

| Kind | Use it to | Runs on |
|---|---|---|
| Worker node | Lend a GPU or CPU to the app. | Any machine that can read your media. |
| Plex database node | Let the app write to a Plex on another machine. | The machine Plex runs on. |

A worker node does previews, Intro & Credits detection, loudness and voice activity. A Plex database node is for markers,
chapter thumbnails, loudness, voice activity and Library Health counts. Its image is named `plex-marker-agent`.

Overview with screenshots: [Nodes](https://mediapreviewgenerator.dev/remote-nodes/). Node states and more:
[the nodes guide](https://mediapreviewgenerator.dev/guides/#remote-nodes).

## Worker node

A worker node is the app's own image started with `MODE=node`. On a Mac with Apple silicon, install it natively so it
can use the GPU: see [`macos/README-worker.md`](macos/README-worker.md).

You need:

- Docker on the other machine.
- Read access to your media from that machine.
- The app's exact image tag. A worker node must run the same version as the app.

To set it up:

1. In the app, open **Settings → Nodes → Add node → Help with the work**.
2. Follow [Set up a worker node](https://mediapreviewgenerator.dev/remote-nodes/#set-up-a-worker-node).

For Docker Compose, use [`worker/docker-compose.yml`](worker/docker-compose.yml). If the node can't reach the app,
[add it by address](https://mediapreviewgenerator.dev/remote-nodes/#add-a-node-by-address).

### Worker node settings

| Variable | What it does |
|---|---|
| `MODE=node` | Starts the node instead of the app. |
| `APP_URL` | The app's address, as the node reaches it. |
| `NODE_CODE` | The one-time code from **Add node**. Needed the first time. |
| `NODE_NAME` | The name the app shows. Default: the hostname. |
| `NODE_PORT` | The port inside the container, for a node added by address (default `9494`). |
| `NODE_KEY` | Your own key, for a node added by address. |
| `FILE__NODE_KEY` | The path of a file holding the key, such as a Docker secret. |

If you change `NODE_PORT`, change the published port (`-p`) to match.

A `NODE_KEY` is 16 to 200 printable characters with no spaces. Without one, the node makes its own. To make one:

```bash
openssl rand -hex 24
```

The `FILE__` prefix works for any node setting except `MODE`, `PUID`, `PGID` and `TZ`. All node settings are in the
[reference](https://mediapreviewgenerator.dev/reference/#nodes).

### Update a worker node

Update the node to the app's tag whenever you update the app. Until then it shows **Update needed** and gets no work.
`/config` stays, so the node keeps its id and key.

[Updating a node](https://mediapreviewgenerator.dev/guides/#updating-a-node) has the commands.

### Remove a worker node

1. Click **Remove** (the bin) on its card under **Settings → Nodes**. It leaves its worker groups, and a group with no
   other device is removed too.
2. Stop it on its machine:

```bash
docker stop media-preview-node
docker rm media-preview-node
```

## Plex database node

In the app, open **Settings → Nodes → Add node → Open Plex's database**. It gives you the command to run beside Plex,
connects to the node and asks which Plex server to use it for.

To install it another way:

| Where Plex is | Use |
|---|---|
| Docker, Linux, Unraid or a NAS | The container in [`plex-db/`](plex-db/) |
| Installed on Windows | The Windows program in [`windows/`](windows/) |
| Installed on a Mac with Apple silicon | The macOS program in [`macos/`](macos/) |

Then add it with **Add node → Connect by address instead**.

Its version doesn't have to match the app's. The app says when it needs an update.
